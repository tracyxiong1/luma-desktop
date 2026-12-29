#!/usr/bin/env python3
"""Wait for the session worker's instance registration before same-PID exec.

Two anonymous pipes and an optional sealed content descriptor cross this
boundary. The status pipe closes on exec. No display is opened here.
"""
import argparse
import errno
import fcntl
import json
import os
import select
import sys


def adopt_components():
    """Retain orphan ancestry at the launcher, never at the shared worker."""
    import ctypes
    # PR_SET_CHILD_SUBREAPER survives exec but is not inherited on fork.
    # No new process, signal handler or permission to signal another group.
    pr_set_child_subreaper = 36
    if ctypes.CDLL(None, use_errno=True).prctl(pr_set_child_subreaper, 1, 0, 0, 0):
        # A restricted runtime can decline this optional feature. Run the
        # program with the usual ownership checks and no adopted children.
        print('Component adoption unavailable:', os.strerror(ctypes.get_errno()), file=sys.stderr)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--go-fd', type=int, required=True)
    parser.add_argument('--status-fd', type=int, required=True)
    parser.add_argument('--adopt-components', action='store_true')
    parser.add_argument('--content-fd', type=int)
    parser.add_argument('--portal-reader', type=int, action='append', default=[])
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    status = args.status_fd
    stage = 'registration'
    try:
        if not command or args.go_fd < 3 or status < 3 or args.go_fd == status:
            raise ValueError('Invalid application exec gate arguments')
        if args.content_fd is not None and(args.content_fd<3 or args.content_fd in(args.go_fd,status)):
            raise ValueError('Invalid application content descriptor')
        # pass_fds clears CLOEXEC in the new interpreter. Reinstate it before
        # the target application can inherit the execution status descriptor.
        fcntl.fcntl(status, fcntl.F_SETFD, fcntl.fcntl(status, fcntl.F_GETFD) | fcntl.FD_CLOEXEC)
        if not select.select([args.go_fd], [], [], 10)[0]:
            raise TimeoutError('Application instance registration timed out')
        if os.read(args.go_fd, 4) != b'GO\n':
            raise RuntimeError('Application instance registration was not acknowledged')
        os.close(args.go_fd)
        if args.content_fd is not None:
            from application_content import read_sealed_content
            try:
                content = read_sealed_content(args.content_fd, command)
                stage = 'content'
                if content.terminal_folder:
                    directory = content.open_terminal_directory()
                    try:
                        os.fchdir(directory)
                        if not os.access('.', os.R_OK | os.X_OK, effective_ids=True):
                            raise PermissionError(errno.EACCES, 'The selected folder is no longer readable')
                    finally:
                        os.close(directory)
                else:
                    content.validate_files()
            finally:
                os.close(args.content_fd)
        stage = 'exec'
        if args.adopt_components:
            adopt_components()
        if args.portal_reader:
            from portal_launch_lifetime import require_live_request
            for reader in args.portal_reader:
                os.set_inheritable(reader, False)
            require_live_request(*args.portal_reader)
        os.execve(command[0], command, os.environ)
    except (OSError, ValueError, RuntimeError, TimeoutError) as error:
        message = {'status': 'exec_failed', 'error': type(error).__name__,
                   'detail': str(error)[:256], 'errno': getattr(error, 'errno', None)}
        if stage == 'content':
            default = {errno.ENOENT: 'document_missing', errno.ENOTDIR: 'document_missing',
                       errno.EACCES: 'document_unreadable', errno.EPERM: 'document_unreadable'}
            message['content_error'] = getattr(error, 'code', default.get(message['errno'], 'document_unavailable'))
        try:
            encoded = json.dumps(message).encode() + b'\n'
            if len(encoded) > 1024:
                message['detail'] = message['detail'][:64]
                encoded = json.dumps(message).encode() + b'\n'
            os.write(status, encoded)
        except OSError:
            pass
        return 125


if __name__ == '__main__':
    sys.exit(main())
