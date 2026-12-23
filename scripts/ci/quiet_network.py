"""Run a command that cannot see network interfaces come and go: quiet_network.py COMMAND [ARG...]

Chromium cancels waiting requests, even local ones, when any interface of the host changes
(net::ERR_NETWORK_CHANGED), and every container that starts or stops on this machine is such a
change. It learns of them from a netlink socket; without one it assumes that it is online. So this
refuses netlink sockets to the command and its children (a seccomp filter) and changes nothing else.
Where the filter cannot be installed, it says so and runs the command as it is.
"""
import ctypes
import errno
import os
import platform
import signal
import struct
import sys

# machine: (audit architecture, number of the socket system call)
SYSTEMS = {"x86_64": (0xC000003E, 41), "aarch64": (0xC00000B7, 198)}
PR_SET_SECCOMP, PR_SET_NO_NEW_PRIVS, SECCOMP_MODE_FILTER = 22, 38, 2
AF_NETLINK = 16
LOAD, JUMP_IF_EQUAL, RETURN = 0x20, 0x15, 0x06
REFUSE, ALLOW = 0x00050000 | errno.EAFNOSUPPORT, 0x7FFF0000


class Program(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ushort), ("instructions", ctypes.c_void_p)]


def refuse_netlink() -> None:
    if platform.machine() not in SYSTEMS or sys.byteorder != "little":
        raise OSError(errno.ENOSYS, f"no filter for {platform.machine()}")
    architecture, socket_call = SYSTEMS[platform.machine()]
    # (operation, skip when equal, skip when not, value); the data is seccomp_data: call 0, architecture 4, first argument 16.
    program = [(LOAD, 0, 0, 4), (JUMP_IF_EQUAL, 0, 5, architecture), (LOAD, 0, 0, 0), (JUMP_IF_EQUAL, 0, 3, socket_call),
               (LOAD, 0, 0, 16), (JUMP_IF_EQUAL, 0, 1, AF_NETLINK), (RETURN, 0, 0, REFUSE), (RETURN, 0, 0, ALLOW)]
    code = ctypes.create_string_buffer(b"".join(struct.pack("HBBI", *line) for line in program))
    filter_ = Program(len(program), ctypes.addressof(code))
    prctl = ctypes.CDLL(None, use_errno=True).prctl
    zero = ctypes.c_ulong(0)
    if (prctl(PR_SET_NO_NEW_PRIVS, ctypes.c_ulong(1), zero, zero, zero)
            or prctl(PR_SET_SECCOMP, ctypes.c_ulong(SECCOMP_MODE_FILTER), ctypes.byref(filter_), zero, zero)):
        raise OSError(ctypes.get_errno(), "the filter was refused")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("usage: quiet_network.py COMMAND [ARG...]")
    try:
        refuse_netlink()
    except OSError as error:
        print(f"quiet_network: network changes can still cancel requests: {error}", file=sys.stderr, flush=True)
    # Python ignores these two, and a command inherits that; give it the usual ones.
    for ignored in (signal.SIGPIPE, signal.SIGXFSZ):
        signal.signal(ignored, signal.SIG_DFL)
    try:
        os.execvp(sys.argv[1], sys.argv[1:])
    except OSError as error:
        print(f"quiet_network: {sys.argv[1]}: {error.strerror}", file=sys.stderr)
        sys.exit(127 if error.errno == errno.ENOENT else 126)
