"""Access waitid when a macOS Python build does not expose it in os."""

import ctypes
import errno
import os


# Darwin definitions from sys/wait.h and sys/signal.h.
P_PID = 1
WNOHANG = 0x01
WEXITED = 0x04
WNOWAIT = 0x20
CLD_EXITED = 1


class Siginfo(ctypes.Structure):
    _fields_ = [
        ("si_signo", ctypes.c_int),
        ("si_errno", ctypes.c_int),
        ("si_code", ctypes.c_int),
        ("si_pid", ctypes.c_int),
        ("si_uid", ctypes.c_uint),
        ("si_status", ctypes.c_int),
        ("si_addr", ctypes.c_void_p),
        ("si_value", ctypes.c_void_p),
        ("si_band", ctypes.c_long),
        ("_pad", ctypes.c_ulong * 7),
    ]


_waitid = ctypes.CDLL(None, use_errno=True).waitid
_waitid.argtypes = [ctypes.c_int, ctypes.c_uint, ctypes.POINTER(Siginfo), ctypes.c_int]
_waitid.restype = ctypes.c_int


def peek_exit(pid):
    """Read a child's exit status without allowing its PID to be reused."""
    while True:
        state = Siginfo()
        if _waitid(P_PID, pid, ctypes.byref(state), WEXITED | WNOHANG | WNOWAIT) == 0:
            if not state.si_pid:
                return None
            return state.si_status if state.si_code == CLD_EXITED else -state.si_status
        error = ctypes.get_errno()
        if error != errno.EINTR:
            raise OSError(error, os.strerror(error))
