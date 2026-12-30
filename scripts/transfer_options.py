"""Transfer grants shared by the launchers, session supervisor and gateway."""

OPTIONS = {
    'clipboard': 'allow clipboard transfers in both directions',
    'files': 'allow file uploads and downloads',
    'clipboard-send': 'send clipboard data from the browser to the desktop',
    'clipboard-receive': 'read the desktop clipboard in the browser',
    'file-upload': 'upload from the browser to the desktop Inbox',
    'file-download': 'list and download the desktop Outbox in the browser',
}


def add_transfer_options(parser, *, session=False):
    prefix = '--with-remote-' if session else '--'
    for name, description in OPTIONS.items():
        parser.add_argument(prefix + name, dest=name.replace('-', '_'), action='store_true', help=description)


def transfer_flags(args, *, session=False):
    prefix = '--with-remote-' if session else '--'
    return [prefix + name for name in OPTIONS if getattr(args, name.replace('-', '_'))]
