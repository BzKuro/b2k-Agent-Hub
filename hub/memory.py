"""Release transient large-transfer heap pages after their lifetime ends."""
import ctypes
import gc
import threading

_lock=threading.Lock()
try:
    _trim=ctypes.CDLL(None).malloc_trim
    _trim.argtypes=[ctypes.c_size_t]
    _trim.restype=ctypes.c_int
except (AttributeError,OSError):
    _trim=None


def release_heap():
    # CPython releases objects but glibc may retain fragmented arenas across
    # repeated large uploads on different executor threads. This optional
    # optimization is not a resource limit and never changes request results.
    with _lock:
        try:
            gc.collect()
            if _trim is not None:_trim(0)
        except Exception:
            # Heap release is only a best-effort optimization; an acknowledged
            # result or a valid request must never depend on it.
            pass
