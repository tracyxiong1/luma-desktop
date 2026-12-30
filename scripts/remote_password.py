"""Opt-in password login for the loopback viewer. No plaintext configuration."""
import getpass
import hashlib
import hmac
import os
from pathlib import Path
import secrets
import threading
import time
import warnings

if __package__:
    from .profile_record import read_private_json, write_private_json
else:
    from profile_record import read_private_json, write_private_json


FORMAT = 'luma-scrypt-v1'


def default_path():
    return Path.home() / '.config' / 'luma' / 'remote-password.json'


def derive(password, salt):
    return hashlib.scrypt(password.encode('utf-8'), salt=salt, n=2**17, r=8, p=1,
                          dklen=32, maxmem=160 * 1024 * 1024)


def read_record(path):
    try:
        record = read_private_json(path, 512)
        if isinstance(record, dict) and record.get('format') == FORMAT:
            salt = bytes.fromhex(record['salt'])
            digest = bytes.fromhex(record['digest'])
            if len(salt) == 16 and len(digest) == 32:
                return salt, digest
    except (TypeError, KeyError, ValueError):
        pass
    raise ValueError('Expected a private Luma password record. Run ./luma password set')


def set_password(path):
    path = path.expanduser()
    if os.path.lexists(path):
        read_record(path)  # Never replace an unrelated file.
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)
        try:
            password = getpass.getpass('New Luma access password (15–128 characters): ')
            if not 15 <= len(password) <= 128 or not password.strip():
                raise ValueError('Use 15–128 characters for the access password')
            if getpass.getpass('Confirm access password: ') != password:
                raise ValueError('Passwords do not match')
        except (getpass.GetPassWarning, EOFError):
            raise ValueError('Use an interactive terminal with hidden input') from None
    salt = secrets.token_bytes(16)
    record = dict(format=FORMAT, salt=salt.hex(), digest=derive(password, salt).hex())
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_private_json(path, record)


class PasswordLogin:
    """One bounded verifier per gateway. Slow work never holds the desktop lock."""

    def __init__(self, path, clock=time.monotonic):
        self.path = path
        self.salt, self.digest = read_record(path)
        self.clock = clock
        self.next_check = clock() + 1
        self.lock = threading.Lock()
        self.failures = 0
        self.retry_at = 0
        self.cookie = secrets.token_urlsafe(32)

    def changed(self):
        now = self.clock()
        if now < self.next_check:
            return False
        self.next_check = now + 1
        try:
            return read_record(self.path) != (self.salt, self.digest)
        except (OSError, ValueError):
            return True

    def verify(self, password):
        if not isinstance(password, str) or not 15 <= len(password) <= 128:
            return 403
        if not self.lock.acquire(blocking=False):
            return 429
        try:
            if self.clock() < self.retry_at:
                return 429
            try:
                valid = hmac.compare_digest(derive(password, self.salt), self.digest)
            except (ValueError, MemoryError):
                valid = False
            if valid:
                self.failures = 0
                return 200
            self.failures = min(8, self.failures + 1)
            if self.failures >= 3:
                self.retry_at = self.clock() + min(30, 2 ** (self.failures - 3))
            return 403
        finally:
            self.lock.release()
