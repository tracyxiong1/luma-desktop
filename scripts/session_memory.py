"""Return free heap pages left by startup before we accept client work."""
import ctypes


def release_startup_heap():
    # Other libc implementations may not offer glibc's heap reclamation.
    try:
        trim = ctypes.CDLL(None).malloc_trim
    except (OSError, AttributeError):
        return
    trim.argtypes = [ctypes.c_size_t]
    trim.restype = ctypes.c_int
    trim(0)
