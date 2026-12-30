"""Remote inactivity settings shared by the desktop CLI, supervisor and gateway."""


def _prefix(gateway):
    return '--idle-' if gateway else '--remote-idle-'


def add_idle_options(parser, *, gateway=False):
    prefix = _prefix(gateway)
    parser.add_argument(prefix + 'timeout', dest='idle_timeout', type=int, metavar='SECONDS',
                        help='disconnect the controller after this many idle seconds (default 0, disabled)')
    parser.add_argument(prefix + 'warning', dest='idle_warning', type=int, metavar='SECONDS',
                        help='warn before an idle disconnect (default half the timeout up to 60 seconds, 0 disables)')


def idle_seconds(parser, args, *, gateway=False):
    prefix = _prefix(gateway)
    timeout = args.idle_timeout or 0
    if not 0 <= timeout <= 2147483647:
        parser.error(f'{prefix}timeout must be between 0 and 2147483647')
    warning = args.idle_warning
    if warning is None:
        warning = min(60, timeout // 2)
    if warning != 0 and not 0 < warning < timeout:
        parser.error(f'{prefix}warning must be 0 or positive and less than {prefix}timeout')
    return timeout, warning


def idle_flags(parser, args, *, to_gateway=False):
    timeout, warning = idle_seconds(parser, args)
    if not timeout:
        return ()
    prefix = _prefix(to_gateway)
    return (prefix + 'timeout', str(timeout), prefix + 'warning', str(warning))
