"""Move this process into a private network namespace.

Abstract unix sockets (such as Xwayland's @/tmp/.X11-unix/X0) are shared by every
process in a network namespace, whatever its user or mount namespace. Once the
harness has fetched fixtures and built the app, it enters a fresh user and network
namespace with only loopback up, so nothing a shot starts can reach the desktop's
X server or the network. Everything it starts afterwards inherits that namespace.

Xwayland refuses an X socket directory it does not own, and inside the user namespace
the host's root-owned /tmp/.X11-unix belongs to nobody, so a private mount namespace
then puts a fresh tmpfs there. When the directory is missing or already ours (a CI job
with a private /tmp), no mount is needed, which matters where mounts are refused even
in a namespace of one's own (under a Landlock domain that handles filesystem access).
"""

from __future__ import annotations

import ctypes
import ctypes.util
import fcntl
import os
import socket
import struct
from pathlib import Path

SIOCGIFFLAGS = 0x8913
SIOCSIFFLAGS = 0x8914
IFF_UP = 0x1
MS_REC = 0x4000
MS_PRIVATE = 0x40000
X11_SOCKETS = Path("/tmp/.X11-unix")
_IFREQ = struct.Struct("16sH22x")


class IsolationError(RuntimeError):
    """The kernel refused a private network namespace."""


def enter_private_network(proc: Path = Path("/proc/self")) -> None:
    uid, gid = os.getuid(), os.getgid()
    try:
        # Decided before the user namespace maps every other owner to nobody.
        foreign = X11_SOCKETS.exists() and X11_SOCKETS.stat().st_uid != uid
        os.unshare(os.CLONE_NEWUSER | os.CLONE_NEWNET | (os.CLONE_NEWNS if foreign else 0))
        (proc / "setgroups").write_text("deny", encoding="ascii")
        (proc / "uid_map").write_text(f"{uid} {uid} 1", encoding="ascii")
        (proc / "gid_map").write_text(f"{gid} {gid} 1", encoding="ascii")
        loopback_up()
        if foreign:
            _mount(None, Path("/"), None, MS_REC | MS_PRIVATE)
            _mount("tmpfs", X11_SOCKETS, "tmpfs", 0, "mode=1777")
        elif not X11_SOCKETS.exists():
            X11_SOCKETS.mkdir()
            # mkdir applies the umask, which would drop the sticky and world-write bits.
            X11_SOCKETS.chmod(0o1777)
    except OSError as e:
        raise IsolationError(
            f"cannot enter a private network namespace ({e}); unprivileged user namespaces may be disabled. "
            "network = 'host' in the scenario runs without it, where the desk can reach every abstract "
            "socket on the host (a desktop's Xwayland among them): use it only on a machine with no session."
        ) from e


def loopback_up() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        reply = fcntl.ioctl(s, SIOCGIFFLAGS, _IFREQ.pack(b"lo", 0))
        flags = _IFREQ.unpack(reply)[1]
        fcntl.ioctl(s, SIOCSIFFLAGS, _IFREQ.pack(b"lo", flags | IFF_UP))


def _mount(source: str | None, target: Path, kind: str | None, flags: int, data: str | None = None) -> None:
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    encoded = [None if v is None else v.encode() for v in (source, str(target), kind, data)]
    if libc.mount(encoded[0], encoded[1], encoded[2], ctypes.c_ulong(flags), encoded[3]) != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, f"mount {target}: {os.strerror(errno)}")
