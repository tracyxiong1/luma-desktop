"""Private restart records for confirmed local document launches."""
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re

from application_content import ContentIntent
from desktop_catalog import identity_error, normalize_uri
from profile_record import read_private_json, write_private_json

MAX_RECORDS = 16
FAILURE_MESSAGES = {
    'document_missing': 'A file is missing.',
    'document_unreadable': 'A file can no longer be read.',
    'document_changed': 'A file changed since the previous session.',
    'document_unavailable': 'A file could not be checked.',
    'application_changed': 'The application command changed.',
    'application_unavailable': 'The saved application is unavailable.',
    'application_failed': 'The application did not open a document window.',
    'service_unavailable': 'The application service is unavailable.',
}


def document_label(document):
    # Only display basenames. Diagnostics and the durable checkpoint retain
    # the original paths; the read-only UI feed does not carry them.
    names = []
    for uri in document.content.uris[:3]:
        _, path = normalize_uri(uri)
        name = Path(path).name
        names.append(''.join(c if c.isprintable() else '\ufffd' for c in name[:128]))
    additional = len(document.content.uris) - len(names)
    return ', '.join(names) + (f' and {additional} more' if additional else '')


@dataclass(frozen=True)
class DocumentLaunch:
    desktop_id: str
    fingerprint: str
    content: ContentIntent

    @property
    def key(self):
        target = json.dumps([self.desktop_id, self.content.uris], ensure_ascii=True)
        return hashlib.sha256(target.encode()).hexdigest()

    def public(self):
        return dict(desktop_id=self.desktop_id, fingerprint=self.fingerprint, content=self.content.public())

    @classmethod
    def parse(cls, value):
        if (not isinstance(value, dict) or set(value) != {'desktop_id', 'fingerprint', 'content'}
                or not isinstance(value['desktop_id'], str)
                or identity_error(value['desktop_id'], 'Saved document')
                or not isinstance(value['fingerprint'], str)
                or not re.fullmatch(r'[a-f0-9]{64}', value['fingerprint'])):
            raise ValueError('Invalid saved document launch')
        content = ContentIntent.parse(value['content'])
        if content.folder or any(source.own is None for source in content.sources):
            raise ValueError('Document recovery requires local files')
        return cls(value['desktop_id'], value['fingerprint'], content)


class DocumentRecovery:
    def __init__(self, path):
        self.path = Path(path)
        self.saved = {}
        self.seen = set()
        self.outcomes = {}
        self.attempted = None
        self.requested = {}
        self.failure_codes = {}
        self.available = True
        self.error = None

    def load(self):
        try:
            value = read_private_json(self.path, 2 * 1024 * 1024)
            if (not isinstance(value, dict) or set(value) != {'version', 'documents'}
                    or type(value['version']) is not int or value['version'] != 1
                    or not isinstance(value['documents'], list) or len(value['documents']) > MAX_RECORDS):
                raise ValueError('Unsupported document recovery record')
            documents = [DocumentLaunch.parse(item) for item in value['documents']]
            records = {document.key: document for document in documents}
            if len(records) != len(documents):
                raise ValueError('Duplicate saved document launch')
            self.saved = records
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError) as error:
            self.available = False
            self.error = str(error)[:256]

    def observe(self, mapped):
        tracked = self.saved.keys() | self.outcomes.keys()
        self.seen.intersection_update(tracked)
        self.seen.update(mapped)
        for key in mapped:
            if key in self.outcomes:
                self.outcomes[key] = {'state': 'running'}
        for key in self.seen - mapped.keys():
            if self.outcomes.get(key, {}).get('state') == 'running':
                self.outcomes[key] = {'state': 'closed'}

        # Open documents take precedence over unresolved entries at the limit.
        desired = dict(list(mapped.items())[:MAX_RECORDS])
        for key, record in self.saved.items():
            if len(desired) >= MAX_RECORDS:
                break
            if key not in self.seen:
                desired[key] = record
        if desired == self.attempted or (desired == self.saved and self.error is None):
            return
        self.attempted = desired
        try:
            write_private_json(self.path, dict(version=1, documents=[record.public() for record in desired.values()]))
            self.saved = desired
            self.error = None
        except OSError as error:
            self.error = f'Could not save document recovery: {error.strerror}'

    def snapshot(self):
        return dict(status='ready' if self.error is None else 'unavailable',
                    saved=len(self.saved), outcomes=dict(self.outcomes), error=self.error)

    def report(self):
        rows = []
        for key, document in self.requested.items():
            status = self.outcomes.get(key, {}).get('state', 'starting')
            detail = FAILURE_MESSAGES[self.failure_codes.get(key, 'application_failed')] if status == 'failed' else ''
            rows.append(dict(title=document_label(document), state=status, detail=detail))
        return dict(enabled=True, available=self.error is None, rows=rows)
