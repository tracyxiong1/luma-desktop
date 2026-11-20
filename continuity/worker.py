#!/usr/bin/env python3
"""Exchange explicit, signed and encrypted transfers through private device profiles."""
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import subprocess
import sys
from tempfile import TemporaryFile
import unicodedata

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from profile_record import read_private_json, write_private_json
from remote_files import FileError, check_name
from session_profile import DIRECTORY_FLAGS, check_directory


GPG = '/usr/bin/gpg'
GPGCONF = '/usr/bin/gpgconf'
MAGIC = b'LUMA-TRANSFER 1\n'
SIGNATURE_MAGIC = b'LUMA-SIGNED 1\n'
MAX_SIGNATURE = 4096
MAX_HEADER = 2048
MAX_TEXT = 32 * 1024
MAX_FILE = 32 * 1024 * 1024
MAX_PACKET = MAX_FILE + 16 * 1024
MAX_KEY = 64 * 1024
MAX_PEERS = 32
FINGERPRINT = re.compile(r'[A-F0-9]{40}')
PAYLOAD_LIMITS = {'text': MAX_TEXT, 'file': MAX_FILE}


class TransferError(ValueError):
    pass


def fingerprint(value):
    if not isinstance(value, str) or not FINGERPRINT.fullmatch(value):
        raise TransferError('Enter the complete 40-character device fingerprint.')
    return value


def device_name(value):
    if (not isinstance(value, str) or not value or len(value.encode()) > 64
            or any(unicodedata.category(char).startswith('C') for char in value)):
        raise TransferError('Enter a device name of up to 64 UTF-8 bytes.')
    return value


def text_bytes(text):
    if not isinstance(text, str) or not text:
        raise TransferError('Enter some text to send.')
    encoded = text.encode()
    if len(encoded) > MAX_TEXT or any(unicodedata.category(char) == 'Cc' and char not in '\t\r\n' for char in text):
        raise TransferError('The transfer requires plain UTF-8 text of up to 32 KiB.')
    return encoded


def read_regular(path, limit):
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), 'rb') as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
            raise TransferError('Choose a regular file within the transfer limit.')
        data = handle.read(limit + 1)
        after = os.fstat(handle.fileno())
    if len(data) != before.st_size or (before.st_mtime_ns, before.st_ctime_ns) != (after.st_mtime_ns, after.st_ctime_ns):
        raise TransferError('The selected file changed. Select it again.')
    return data


def publish_new(path, data):
    path = Path(path)
    name = check_name(path.name)
    directory = os.open(path.parent, DIRECTORY_FLAGS)
    temporary = '.luma-transfer-' + secrets.token_hex(16)
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        finally:
            os.unlink(temporary, dir_fd=directory)
        os.fsync(directory)
    except FileExistsError:
        raise TransferError('A file with that name already exists. Choose another destination.') from None
    finally:
        os.close(directory)


def primary_fingerprints(output, kind):
    result = []
    pending = False
    for line in output.decode('utf-8', 'replace').splitlines():
        fields = line.split(':')
        if fields[0] in ('pub', 'sec', 'sub', 'ssb'):
            pending = fields[0] == kind
        elif pending and fields[0] == 'fpr':
            result.append(fingerprint(fields[9]))
            pending = False
    return result


class Device:
    def __init__(self, root):
        self.root = root
        self.home = root/'openpgp'
        self.home.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(self.home, DIRECTORY_FLAGS)
        try:
            check_directory(fd)
        finally:
            os.close(fd)
        self.environment = {'HOME': str(root), 'PATH': '/usr/bin:/bin', 'LC_ALL': 'C.UTF-8'}
        self.devices_file = root/'devices.json'
        try:
            devices = read_private_json(self.devices_file, 16 * 1024)
        except FileNotFoundError:
            devices = {'version': 1, 'devices': {}}
        if devices['version'] != 1 or not isinstance(devices['devices'], dict) or len(devices['devices']) > MAX_PEERS:
            raise TransferError('The paired-device record cannot be read.')
        self.peers = {fingerprint(key): device_name(name) for key, name in devices['devices'].items()}
        self.identity = None

    def gpgconf(self, operation):
        subprocess.run([GPGCONF, '--homedir', str(self.home), *operation],
                       env=self.environment, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)

    def gpg(self, *arguments, source=b'', descriptors=(), message='OpenPGP could not complete this operation.'):
        flags = ('--homedir', str(self.home), '--no-options', '--batch', '--no-tty',
                 '--no-auto-key-retrieve', '--no-auto-key-import', '--disable-dirmngr',
                 '--pinentry-mode', 'loopback', '--passphrase', '', '--status-fd', '2',
                 '--max-output', str(MAX_PACKET))
        result = subprocess.run([GPG, *flags, *arguments], input=source, capture_output=True,
                                env=self.environment, timeout=12, pass_fds=descriptors)
        if result.returncode != 0:
            raise TransferError(message)
        statuses = [line.removeprefix(b'[GNUPG:] ').split()
                    for line in result.stderr.splitlines() if line.startswith(b'[GNUPG:] ')]
        return result.stdout, statuses

    def open(self):
        self.gpgconf(('--create-socketdir',))
        keys = primary_fingerprints(self.gpg('--with-colons', '--list-secret-keys')[0], 'sec')
        if len(keys) > 1:
            raise TransferError('The device profile has more than one OpenPGP identity.')
        self.identity = keys[0] if keys else None

    def close(self):
        try:
            self.gpgconf(('--kill', 'gpg-agent'))
        finally:
            self.gpgconf(('--remove-socketdir',))

    def state(self):
        return {'identity': self.identity or '', 'peers': [
            {'fingerprint': key, 'name': name} for key, name in self.peers.items()]}

    def require_identity(self):
        if not self.identity:
            raise TransferError('Create a device identity first.')
        return self.identity

    def create(self):
        if not self.identity:
            self.gpg('--quick-generate-key', 'Luma Device <luma@device.invalid>', 'future-default', 'default', '0')
            self.open()

    def export(self, output):
        data, _ = self.gpg('--armor', '--export', self.require_identity())
        if not data:
            raise TransferError('The public device key is unavailable.')
        publish_new(output, data)

    def save_peers(self):
        write_private_json(self.devices_file, {'version': 1, 'devices': self.peers})

    def pair(self, path, expected, name):
        fingerprint(expected)
        device_name(name)
        if expected == self.require_identity():
            raise TransferError('This public key belongs to the current device.')
        if expected not in self.peers and len(self.peers) >= MAX_PEERS:
            raise TransferError('Forget a device before pairing another one.')
        key = read_regular(path, MAX_KEY)
        if not key.startswith(b'-----BEGIN PGP PUBLIC KEY BLOCK-----'):
            raise TransferError('Choose an armored OpenPGP public key.')
        listing, _ = self.gpg('--with-colons', '--import-options', 'show-only', '--dry-run', '--import',
                              source=key, message='The public key could not be read.')
        if primary_fingerprints(listing, 'pub') != [expected] or primary_fingerprints(listing, 'sec'):
            raise TransferError('The file does not contain exactly the public key with the supplied fingerprint.')
        self.gpg('--import-options', 'import-minimal', '--import', source=key)
        self.peers[expected] = name
        self.save_peers()

    def forget(self, peer):
        if peer not in self.peers:
            raise TransferError('The device is already unpaired.')
        del self.peers[peer]
        self.save_peers()
        try:
            self.gpg('--delete-key', peer)
        except TransferError:
            # The pairing record alone authorizes a signature or recipient.
            pass

    def package(self, peer, kind, data, name, output):
        own = self.require_identity()
        if peer not in self.peers:
            raise TransferError('Choose a paired receiving device.')
        header = json.dumps({'sender': own, 'recipient': peer, 'kind': kind, 'name': name, 'size': len(data)},
                            ensure_ascii=True, separators=(',', ':')).encode('ascii')
        contents = MAGIC + header + b'\n' + data
        signature, _ = self.gpg('--local-user', own + '!', '--detach-sign', source=contents)
        signed = SIGNATURE_MAGIC + len(signature).to_bytes(4, 'big') + signature + contents
        packet, _ = self.gpg('--rfc4880', '--trust-model', 'always', '--cipher-algo', 'AES256',
                             '--compress-algo', 'none', '--recipient', peer, '--encrypt', source=signed)
        publish_new(output, packet)

    def verified_contents(self, packet):
        error = 'The transfer could not be decrypted and verified for this device.'
        signed, statuses = self.gpg('--decrypt', source=packet, message=error)
        tags = [row[0] for row in statuses if row]
        if tags.count(b'DECRYPTION_OKAY') != 1 or tags.count(b'GOODMDC') != 1 or not signed.startswith(SIGNATURE_MAGIC):
            raise TransferError(error)
        payload = signed[len(SIGNATURE_MAGIC):]
        size = int.from_bytes(payload[:4], 'big')
        if not 0 < size <= MAX_SIGNATURE or len(payload) <= 4 + size:
            raise TransferError(error)
        contents = payload[4 + size:]
        with TemporaryFile(dir=self.root) as signature:
            signature.write(payload[4:4 + size])
            signature.seek(0)
            fd = signature.fileno()
            _, statuses = self.gpg('--verify', f'/proc/self/fd/{fd}', '-', source=contents,
                                   descriptors=(fd,), message=error)
        signatures = [row[1].decode('ascii') for row in statuses if row and row[0] == b'VALIDSIG']
        rejected = {b'BADSIG', b'ERRSIG', b'EXPSIG', b'EXPKEYSIG', b'REVKEYSIG'}
        if len(signatures) != 1 or any(row and row[0] in rejected for row in statuses):
            raise TransferError(error)
        return signatures[0], contents

    def receive(self, path, expected=None):
        own = self.require_identity()
        packet = read_regular(path, MAX_PACKET)
        digest = sha256(packet).hexdigest()
        if expected is not None and digest != expected:
            raise TransferError('The transfer file changed. Open it again to review the new content.')
        sender, plain = self.verified_contents(packet)
        if sender not in self.peers:
            raise TransferError('The sender is no longer paired with this device.')
        if not plain.startswith(MAGIC):
            raise TransferError('This is not a supported Luma transfer.')
        header, newline, body = plain[len(MAGIC):].partition(b'\n')
        if not newline or len(header) > MAX_HEADER:
            raise TransferError('The transfer header is invalid.')
        metadata = json.loads(header)
        kind, name = metadata['kind'], metadata['name']
        if (metadata['sender'] != sender or metadata['recipient'] != own or kind not in PAYLOAD_LIMITS
                or type(metadata['size']) is not int or metadata['size'] != len(body)
                or len(body) > PAYLOAD_LIMITS[kind]):
            raise TransferError('The transfer header does not match its contents.')
        if kind == 'file':
            check_name(name)
        elif name != '' or text_bytes(body.decode('utf-8')) != body:
            raise TransferError('The text payload could not be read.')
        return dict(kind=kind, name=name, size=len(body), digest=digest, sender=self.peers[sender],
                    fingerprint=sender), body


@contextmanager
def open_device(state):
    root = Path(state)/'continuity'
    root.mkdir(mode=0o700, exist_ok=True)
    directory = os.open(root, DIRECTORY_FLAGS)
    try:
        check_directory(directory)
        lock = os.open('device.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=directory)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            device = Device(root)
            try:
                device.open()
                yield device
            finally:
                device.close()
        finally:
            os.close(lock)
    finally:
        os.close(directory)


def operation(device, request):
    action = request['action']
    result = {}
    if action == 'status':
        pass
    elif action == 'create':
        device.create()
    elif action == 'export':
        device.export(request['output'])
    elif action == 'pair':
        device.pair(request['path'], request['fingerprint'], request['name'])
    elif action == 'forget':
        device.forget(request['peer'])
    elif action == 'send_text':
        device.package(request['peer'], 'text', text_bytes(request['text']), '', request['output'])
    elif action == 'send_file':
        path = Path(request['path'])
        name = check_name(path.name)
        device.package(request['peer'], 'file', read_regular(path, MAX_FILE), name, request['output'])
    elif action in ('review', 'read_text', 'save_file'):
        expected = request['digest'] if action != 'review' else None
        if action != 'review' and (not isinstance(expected, str) or not re.fullmatch(r'[0-9a-f]{64}', expected)):
            raise TransferError('Review the transfer before opening its content.')
        offered, data = device.receive(request['path'], expected)
        if action == 'review':
            result['offer'] = offered
        elif action == 'read_text' and offered['kind'] == 'text':
            result['text'] = data.decode('utf-8')
        elif action == 'save_file' and offered['kind'] == 'file':
            publish_new(request['output'], data)
        else:
            raise TransferError('This action does not match the reviewed transfer.')
    else:
        raise TransferError('Unknown transfer action.')
    return dict(result, **device.state())


def main():
    signal.signal(signal.SIGTERM, lambda signum, _frame: sys.exit(128 + signum))
    try:
        request = json.loads(sys.stdin.buffer.read(MAX_TEXT * 6 + 32768))
        with open_device(os.environ['XDG_STATE_HOME']) as device:
            result = operation(device, request)
        response = dict(ok=True, **result)
    except TransferError as error:
        response = dict(ok=False, error=str(error))
    except BlockingIOError:
        response = dict(ok=False, error='Another transfer window is using this device profile.')
    except (FileError, KeyError, TypeError, ValueError, OSError, RuntimeError, subprocess.SubprocessError):
        response = dict(ok=False, error='The transfer could not be completed. Check the file and device profile.')
    print(json.dumps(response), flush=True)


if __name__ == '__main__':
    main()
