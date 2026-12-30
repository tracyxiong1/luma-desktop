"""Per-browser logins for one desktop. A cookie never contains the private link."""
import hashlib
import secrets
import threading

from profile_record import read_private_json, write_private_json


class BrowserLogins:
    # Bound the private record even when clients repeatedly discard their cookies.
    LIMIT = 4096

    def __init__(self, run, secret):
        self.path = run / 'remote-logins.json'
        self.lock = threading.Lock()
        self.generation = self.digest(secret)
        self.passwords = set()
        self.links = set()
        # Only an explicit keyboard layout reconnect preserves the link secret.
        # As before, password logins never survive gateway replacement.
        try:
            record = read_private_json(self.path, 70 * self.LIMIT)
            if (isinstance(record, dict) and record.get('generation') == self.generation
                    and isinstance(record.get('links'), list) and len(record['links']) <= self.LIMIT
                    and all(isinstance(item, str) and len(item) == 64 for item in record['links'])):
                self.links = set(record['links'])
        except (OSError, ValueError):
            pass

    @staticmethod
    def digest(value):
        return hashlib.sha256(value.encode('ascii')).hexdigest()

    def active(self, login):
        return login in self.passwords or login in self.links

    def lookup(self, cookie):
        if cookie and cookie.isascii():
            login = self.digest(cookie)
            if self.active(login):
                return login
        return None

    def save_links(self, links):
        # Publish a new snapshot only after the atomic private write succeeds.
        # Readers, including the input pump, need not wait for disk I/O.
        write_private_json(self.path, dict(generation=self.generation, links=sorted(links)))
        self.links = links

    def issue(self, cookie, *, private_link, previous=None):
        with self.lock:
            login = self.lookup(cookie)
            # A password check started in another tab before logout may finish
            # afterwards. Do not turn its delayed response into a new login.
            if previous is not None and login != previous:
                return None
            if login is None:
                if len(self.links) + len(self.passwords) >= self.LIMIT:
                    raise OSError('login limit')
                cookie = secrets.token_urlsafe(32)
                login = self.digest(cookie)
            if private_link and login not in self.links:
                self.save_links(self.links | {login})
                self.passwords.discard(login)
            elif not private_link and login not in self.links:
                self.passwords.add(login)
            return cookie

    def revoke(self, login):
        with self.lock:
            if login in self.links:
                self.save_links(self.links - {login})
            self.passwords.discard(login)
