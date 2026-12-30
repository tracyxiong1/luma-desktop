"""Startup diagnostics and the Shell supervisor's Qt event-loop probe."""
import argparse
import os
from time import monotonic_ns, process_time_ns, thread_time_ns

from PySide6.QtCore import QObject, QSocketNotifier, Slot


def parse_args(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--demo', action='store_true')
    parser.add_argument('document', nargs='?')
    args = parser.parse_args(argv)
    if args.document is not None:
        # Content launches get their own application instance. Never attach
        # a filename to the Shell, the input probe or a managed draft session.
        if (not args.demo or not os.environ.get('LUMA_APPLICATION_INSTANCE')
                or os.environ.get('LUMA_MANAGED_NOTES') or not os.path.isabs(args.document)):
            parser.error('A document requires a separate Notes instance and one absolute file path.')
        try:
            args.document.encode('utf-8')
        except UnicodeEncodeError:
            parser.error('Notes requires a UTF-8 file name.')
    return args


def trace_startup(stage, timestamp=None, cpu_ns=None):
    if os.environ.get('LUMA_SHELL_STARTUP_TRACE') == '1':
        stamp = timestamp if timestamp is not None else monotonic_ns()
        process, gui = cpu_ns if cpu_ns is not None else (process_time_ns(), thread_time_ns())
        # Preserve the original wall-clock format for earlier recovery drivers.
        print(f'Shell startup {stage} {stamp}\nShell cpu {stage} {process} {gui}', flush=True)


class ShellHealth(QObject):
    """Answer the session supervisor on the same event loop as the UI."""

    def __init__(self, channel, parent):
        super().__init__(parent)
        self.channel = channel
        self.notifier = QSocketNotifier(channel.fileno(), QSocketNotifier.Type.Read, self)
        self.notifier.activated.connect(self.answer_probe)

    def send(self, message):
        if self.channel is None:
            return
        try:
            self.channel.send(message)
        except BlockingIOError:
            pass
        except ConnectionError:
            self.close()

    @Slot()
    def answer_probe(self):
        if self.channel is None:
            return
        try:
            request = self.channel.recv(2)
        except BlockingIOError:
            return
        except ConnectionError:
            request = b''
        if request == b'P':
            self.send(b'A')
        elif not request:
            self.close()

    def close(self):
        self.notifier.setEnabled(False)
        self.channel.close()
        self.channel = None
