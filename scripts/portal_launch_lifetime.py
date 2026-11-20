"""A read-only pipe stays quiet while the frontend's original request is live."""
import fcntl
import os
import select
import stat


class PortalRequestClosed(ValueError):
    pass


def validate_reader(fd):
    if (not stat.S_ISFIFO(os.fstat(fd).st_mode)
            or fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE != os.O_RDONLY):
        raise ValueError('Invalid portal request lifetime descriptor')


def require_live_request(fd):
    poll = select.poll()
    poll.register(fd, select.POLLIN | select.POLLHUP)
    if poll.poll(0):
        raise PortalRequestClosed('The original portal request closed before delivery')
