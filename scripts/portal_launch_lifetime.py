"""Read-only pipes stay quiet while a portal request and its backend are live."""
import fcntl
import os
import select
import signal
import stat


class PortalRequestClosed(ValueError):
    pass


def reveal_activation_token(value):
    # Keep an opaque Wayland token in the narrow FileManager1 handoff. The
    # compositor decides whether its original input still permits activation.
    if isinstance(value, str) and 1 <= len(value) <= 256 and all('!' <= char <= '~' for char in value):
        return value
    return ''


def validate_reader(fd):
    if (not stat.S_ISFIFO(os.fstat(fd).st_mode)
            or fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE != os.O_RDONLY):
        raise ValueError('Invalid portal request lifetime descriptor')


def validate_launch_request(fd):
    """Return whether the call came through a synchronous pidfd lifetime."""
    try:
        validate_reader(fd)
    except ValueError:
        # The standard file manager interface has a synchronous caller and
        # no request pipe. Its supervised frontend's pidfd covers that call.
        try:
            signal.pidfd_send_signal(fd, 0)
        except ProcessLookupError as error:
            raise PortalRequestClosed('The original portal request closed before delivery') from error
        return True
    return False


def require_live_request(*readers):
    poll = select.poll()
    for reader in readers:
        poll.register(reader, select.POLLIN | select.POLLHUP)
    if poll.poll(0):
        raise PortalRequestClosed('The original portal request closed before delivery')
