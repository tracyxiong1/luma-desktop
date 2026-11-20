"""Execute a widget after closing filesystem, network and process creation syscalls."""
import ctypes
import errno
import json
import os
import resource
import sys


ALLOWED = (
    'read', 'write', 'close', 'exit', 'exit_group', 'futex', 'brk', 'mmap', 'munmap',
    'mremap', 'mprotect', 'madvise', 'clock_gettime', 'clock_nanosleep', 'nanosleep',
    'rt_sigaction', 'rt_sigprocmask', 'rt_sigreturn', 'sigaltstack', 'getpid', 'gettid',
)


def restrict_syscalls(seccomp):
    seccomp.seccomp_init.argtypes = [ctypes.c_uint32]
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    seccomp.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    seccomp.seccomp_load.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_release.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_release.restype = None
    context = seccomp.seccomp_init(0x00050000 | errno.EPERM)  # SCMP_ACT_ERRNO
    if not context:
        raise RuntimeError('Cannot initialize the widget seccomp filter')
    try:
        for name in ALLOWED:
            syscall = seccomp.seccomp_syscall_resolve_name(name.encode('ascii'))
            if syscall < 0 or seccomp.seccomp_rule_add(context, 0x7fff0000, syscall, 0):  # SCMP_ACT_ALLOW
                raise RuntimeError('Cannot add a widget seccomp rule')
        if seccomp.seccomp_load(context):
            raise RuntimeError('Cannot enable widget seccomp confinement')
    finally:
        seccomp.seccomp_release(context)


def main():
    with open('/widget.py', 'rb') as program:
        source = program.read(32769)
    if len(source) > 32768:
        return 2
    seccomp = ctypes.CDLL('libseccomp.so.2')
    os.closerange(3, os.sysconf('SC_OPEN_MAX'))
    resource.setrlimit(resource.RLIMIT_AS, (64 << 20, 64 << 20))
    resource.setrlimit(resource.RLIMIT_CPU, (30, 30))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (3, 3))
    restrict_syscalls(seccomp)
    namespace = {'__name__': '__widget__'}
    exec(compile(source.decode('utf-8'), '/widget.py', 'exec'), namespace)
    render = namespace['render']
    while inputs := os.read(0, 128):
        value = render(json.loads(inputs))
        if not isinstance(value, str) or not 1 <= len(value) <= 40 or not value.isprintable():
            return 2
        os.write(1, json.dumps(value, ensure_ascii=False).encode('utf-8'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
