"""Session grants for transfers, named from the viewer's perspective."""
from dataclasses import dataclass

from clipboard_png import MAX_BYTES as PNG_MAX_BYTES
from input_owner import CLIPBOARD_INLINE_BYTES, CLIPBOARD_MAX_BYTES
from remote_files import CAPABILITY


# Upload bodies stream directly. Progress and reveal use JSON, but still
# belong to the same upload grant. Listing includes search and resume checks.
FILE_UPLOADS = ('/files/upload', '/files/upload/resume', '/files/upload-directory')
FILE_ARCHIVES = ('/files/archive', '/files/archive-directory')
UPLOAD_ROUTES = (*FILE_UPLOADS, '/files/upload/progress', '/files/reveal')
DOWNLOAD_ROUTES = (*FILE_ARCHIVES, '/files/list', '/files/download')
FILE_ROUTES = (*UPLOAD_ROUTES, *DOWNLOAD_ROUTES)


@dataclass(frozen=True)
class TransferPermissions:
    upload: bool
    download: bool
    send: bool
    receive: bool

    @classmethod
    def from_args(cls, args):
        return cls(upload=args.files or args.file_upload, download=args.files or args.file_download,
                   send=args.clipboard or args.clipboard_send, receive=args.clipboard or args.clipboard_receive)

    @property
    def files(self):
        return self.upload or self.download

    @property
    def clipboard(self):
        return self.send or self.receive

    def allows_file(self, path):
        return (self.upload and path in UPLOAD_ROUTES) or (self.download and path in DOWNLOAD_ROUTES)

    def allows_clipboard(self, operation):
        return (self.send and operation == 'send') or (self.receive and operation == 'receive')

    def file_capability(self):
        if self.files:
            return dict(CAPABILITY, upload=self.upload, download=self.download)

    def clipboard_capability(self, image):
        if self.clipboard:
            capability = dict(max_bytes=CLIPBOARD_MAX_BYTES if image else CLIPBOARD_INLINE_BYTES,
                              html_max_bytes=CLIPBOARD_INLINE_BYTES, send=self.send, receive=self.receive,
                              html_send=self.send, html_receive=self.receive)
            if image:
                capability['png_max_bytes'] = PNG_MAX_BYTES
            return capability
