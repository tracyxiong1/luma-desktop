#!/usr/bin/env python3
"""Sample foreground usage outside the compositor and desktop Shell."""
from collections import Counter
from datetime import date, datetime, timedelta
import os
from pathlib import Path
import signal
import sqlite3
import threading
import time

from application_dbus import bus_call, bus_command
from control_client import ControlClient
from desktop_catalog import EntryError
from usage_store import UNIDENTIFIED, UsageStore


POLL_SECONDS = 0.5
FLUSH_MS = 4000
IDLE_LIMIT_MS = 5 * 60 * 1000
NOTIFICATIONS = ('org.freedesktop.Notifications', '/org/freedesktop/Notifications',
                 'org.freedesktop.Notifications')


def split_days(start, end, duration):
    first = datetime.fromtimestamp(start / 1000).date()
    last = datetime.fromtimestamp(end / 1000).date()
    if first == last:
        return [(first.isoformat(), duration)]
    if first + timedelta(days=1) != last:
        return []
    boundary = int(datetime.combine(last, datetime.min.time()).timestamp() * 1000)
    before = min(duration, max(0, boundary - start))
    return [(day.isoformat(), elapsed) for day, elapsed in
            ((first, before), (last, duration - before)) if elapsed > 0]


def foreground(client, *, idle_limit_ms=IDLE_LIMIT_MS):
    reply = client.request('usage_foreground')
    if reply['status'] != 'accepted':
        raise RuntimeError('Foreground observation unavailable')
    idle_ms = reply.get('idle_ms', 0)
    if idle_ms is None:
        return None
    if type(idle_ms) is not int or idle_ms < 0:
        raise ValueError('Invalid foreground activity age')
    if idle_ms >= idle_limit_ms:
        return None
    value = reply['foreground']
    if value is None:
        return None
    identity, name = value['id'], value['name']
    if not (identity == UNIDENTIFIED or identity.endswith('.desktop')) or not isinstance(name, str):
        raise ValueError('Invalid foreground application')
    return identity, name


class Collector:
    def __init__(self, store):
        self.store = store
        self.generation = None
        self.previous = None
        self.pending = Counter()
        self.names = {}
        self.last_write = time.monotonic_ns() // 1_000_000

    def read_consent(self):
        enabled, generation = self.store.mode()
        if generation != self.generation or not enabled:
            self.previous = None
            self.pending.clear()
            self.names.clear()
            self.generation = generation
        return enabled

    def sample(self, app, monotonic, wall):
        previous = self.previous
        self.previous = (app, monotonic, wall) if app else None
        if app and previous and previous[0][0] == app[0]:
            elapsed = monotonic - previous[1]
            if 0 < elapsed <= 1500 and abs(wall - previous[2] - elapsed) <= 500:
                days = split_days(previous[2], wall, elapsed)
                for day, duration in days:
                    self.pending[day, app[0]] += duration
                if days:
                    self.names[app[0]] = app[1]
        if monotonic >= self.last_write + FLUSH_MS:
            self.flush(monotonic)
            return True
        return False

    def flush(self, monotonic):
        if self.pending:
            self.store.record(self.generation, [(day, identity, self.names[identity], duration)
                              for (day, identity), duration in self.pending.items()])
            self.pending.clear()
            self.names.clear()
        self.last_write = monotonic


def notify_reminder(store, generation, today):
    try:
        command = bus_command(os.environ)
    except EntryError:
        return
    reminder = store.claim_reminder(generation, today)
    if reminder is None:
        return
    _, name, minutes = reminder
    try:
        bus_call(command, time.monotonic() + 1, NOTIFICATIONS, 'Notify', 'susssasa{sv}i',
                 'Usage Time', '0', '', 'Daily usage reminder',
                 f'{minutes} min of foreground use for {name[:160]}.', '0', '0', '6000')
    except (EntryError, OSError):
        # Keep the claim if delivery is uncertain, so a restart cannot repeat it.
        pass


def main():
    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    runtime = Path(os.environ['XDG_RUNTIME_DIR'])
    store = UsageStore(os.environ['XDG_STATE_HOME'])
    collector = Collector(store)
    client = None
    pruned = None
    ready = runtime/'usage-time.ready'
    ready.touch(mode=0o600)
    try:
        while not stop.is_set():
            try:
                today = date.today()
                if today != pruned:
                    store.prune(today)
                    pruned = today
                if collector.read_consent():
                    if client is None:
                        client = ControlClient(runtime, periodic_poll=True)
                    app = foreground(client)
                    flushed = collector.sample(app, time.monotonic_ns() // 1_000_000, time.time_ns() // 1_000_000)
                    if flushed and app is not None:
                        notify_reminder(store, collector.generation, today)
                elif client is not None:
                    client.close()
                    client = None
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                collector.previous = None
                if client is not None:
                    client.close()
                    client = None
            stop.wait(POLL_SECONDS)
    finally:
        try:
            collector.flush(time.monotonic_ns() // 1_000_000)
        finally:
            if client is not None:
                client.close()
            store.close()
            ready.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
