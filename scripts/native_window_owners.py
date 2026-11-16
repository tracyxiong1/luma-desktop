"""Hold observed native owners until their exact Core admission is retired.

These pidfds observe clients; they never signal, reap or create LaunchSlots.
"""
from dataclasses import dataclass
import os
from pathlib import Path
import select
import time
from desktop_catalog import EntryError


def decimal(value):
    return (isinstance(value, str) and 0 < len(value) <= 20 and value.isascii()
            and value.isdecimal() and value == str(int(value)) and 0 < int(value) < 2**64)


@dataclass
class NativeWindowOwner:
    window: str
    client: str
    binding: str
    identity: object


class NativeWindowOwners:
    def native_owner_key(self, window):
        if window.get('backend') != 'wayland' or window.get('role') != 'application':
            return None
        wid, client = str(window.get('id')), window.get('client_generation')
        return (wid, client) if decimal(wid) and decimal(client) else None

    def retire_native_owner(self, key):
        owner = self.native_owners.get(key)
        if owner is None:
            return True
        if self.worker_control is not None and not self.worker_failed:
            try:
                self.worker_request('worker_retire_native_window_owner', window=owner.window,
                    client_generation=owner.client, owner_binding=owner.binding)
            except (OSError, ValueError, RuntimeError):
                self.fail_worker('Native owner retirement was not acknowledged')
                return False
        self.native_owners.pop(key, None)
        owner.identity.close()
        return True

    def clear_native_owners(self):
        for key in list(self.native_owners):
            if not self.retire_native_owner(key):
                return
        self.native_owner_failures.clear()

    def prove_native_unmanaged(self, identity):
        """A failed ancestry lookup is not proof that a process is unmanaged."""
        roots = {(slot.identity.pid, slot.identity.start_ticks) for slot in self.slots.values()
                 if slot.identity is not None and slot.identity.live() and not slot.retired}
        chain, current = [], identity.pid
        try:
            for _ in range(32):
                fd = os.pidfd_open(current)
                try:
                    fields = Path('/proc', str(current), 'stat').read_text().rsplit(') ', 1)[1].split()
                    parent, ticks = int(fields[1]), fields[19]
                except BaseException:
                    os.close(fd)
                    raise
                chain.append((current, parent, ticks, fd))
                if (current, ticks) in roots:
                    raise EntryError('Native process has an unresolved held application ancestor')
                if parent <= 1:
                    break
                if parent in [row[0] for row in chain]:
                    raise EntryError('Native process ancestry cycle')
                current = parent
            else:
                raise EntryError('Native process ancestry exceeds the observation bound')
            for pid, parent, ticks, fd in chain:
                fields = Path('/proc', str(pid), 'stat').read_text().rsplit(') ', 1)[1].split()
                if (select.select([fd], [], [], 0)[0] or fields[19] != ticks
                        or int(fields[1]) != parent):
                    raise EntryError('Native process ancestry changed while held')
            if not identity.live() or chain[0][2] != identity.start_ticks:
                raise EntryError('Native process identity ended before admission')
        finally:
            for _pid, _parent, _ticks, fd in chain:
                os.close(fd)

    def bind_native_window_owners(self):
        live = {key for window in self.core_state['windows']
                if (key := self.native_owner_key(window)) is not None}
        for key, owner in list(self.native_owners.items()):
            if key not in live or not owner.identity.live():
                if not self.retire_native_owner(key):
                    return
        self.native_owner_failures = {key: value for key, value in self.native_owner_failures.items()
                                      if key in live}
        if self.worker_control is None or self.worker_failed:
            return
        attempted = 0
        for window in self.core_state['windows']:
            key = self.native_owner_key(window)
            if key is None or key in self.native_owners or window.get('launch_instance_generation'):
                continue
            failures, retry = self.native_owner_failures.get(key, (0, 0))
            if failures >= 8 or retry > time.monotonic() or attempted >= 2:
                continue
            if len(self.native_owners) >= 1024:
                break
            attempted += 1
            identity = None
            try:
                pid = window.get('pid')
                if type(pid) is not int or pid <= 0:
                    raise EntryError('Native peer credentials unavailable')
                identity = self.identity(pid)
                matched = self.match_process(pid, identity.start_ticks)
                if matched is None:
                    self.prove_native_unmanaged(identity)
                if not identity.live():
                    raise EntryError('Native process ended during classification')
                reply = self.worker_request('worker_bind_native_window_owner', window=key[0],
                    client_generation=key[1], pid=identity.pid, start_ticks=identity.start_ticks,
                    process_handle_generation=identity.generation)
                binding = reply.get('owner_binding')
                if not decimal(binding):
                    self.fail_worker('Native owner acknowledgement is unavailable')
                    raise EntryError('Native owner acknowledgement is unavailable')
                self.native_owners[key] = NativeWindowOwner(key[0], key[1], binding, identity)
                identity = None
                self.native_owner_failures.pop(key, None)
            except (OSError, ValueError, RuntimeError, IndexError) as error:
                self.native_owner_failures[key] = (failures+1, time.monotonic()+.25*2**min(failures, 4))
                self.audit('native_owner_unavailable', window=key[0], reason=str(error)[:256])
                if self.worker_failed:
                    return
            finally:
                if identity is not None:
                    identity.close()
