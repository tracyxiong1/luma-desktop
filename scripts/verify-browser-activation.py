"""Check token selection without launching a real browser."""
from browser_activation import forward_activation


def main():
    current = 'C0' * 16
    inherited = 'P1' * 16
    for launcher, startup, expected in (
        ('42', current, current),
        ('41', current, inherited),
        (None, current, inherited),
        ('42', 'luma-42-1-2_TIME0', inherited),
        ('42', 'é' * 32, inherited),
        ('42', current[:-1], inherited),
        ('42', '', inherited),
    ):
        env = {'XDG_ACTIVATION_TOKEN': inherited, 'DESKTOP_STARTUP_ID': startup}
        if launcher:
            env['GIO_LAUNCHED_DESKTOP_FILE_PID'] = launcher
        before = dict(env)
        forward_activation(env, 42)
        assert env == dict(before, XDG_ACTIVATION_TOKEN=expected)
    env = {}
    forward_activation(env, 42)
    assert not env


if __name__ == '__main__':
    main()
