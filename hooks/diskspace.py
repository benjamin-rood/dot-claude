"""The disk floors (~/.claude/CLAUDE.md, "Never fill the disk"), shared by disk-floor.py and disk-watchdog.py.

Each floor is plain data: a filesystem, the room below which writing stops, and the room at which the
watchdog resumes what it paused. "Room" is what this user can still write there: the free space, or,
where the filesystem gives the user a quota, the quota left, whichever is smaller.

  /     20 GiB.
  /tmp  2 GiB of the user's quota. Where /tmp is a RAM-backed tmpfs with a per-user quota, a fast writer
        can fill the quota in minutes, and then every session fails with "Disk quota exceeded"; 2 GiB
        leaves room for many one-second watchdog ticks. A writer faster than a floor per tick (2 GiB/s on /tmp, 20 GiB/s on /) can beat
        the watchdog; dd from /dev/zero into a tmpfs can, real output does not.
"""
import ctypes
import errno
import os
import struct
import sys

GIB = 1024**3
FLOORS = [
    {"path": "/", "floor": 20 * GIB, "resume": 25 * GIB},
    {"path": "/tmp", "floor": 2 * GIB, "resume": 4 * GIB},
]


# What quotactl_fd answers when there is no user quota to read: ENOSYS, no quota support in the
# filesystem (btrfs, for example) or the kernel; ESRCH, quotas off or none for this
# user; ENOENT, no quota for this user on XFS (the fd is open, so it cannot mean a missing file).
# Anything else (EPERM under a sandbox, EINVAL from a malformed call) is a failure to measure, and
# raises rather than reading as "no quota".
NO_QUOTA = {errno.ENOSYS, errno.ESRCH, errno.ENOENT}


def quota_left(path):
    """Bytes left of this user's block quota on path's filesystem, or None where there is no quota.
    Only the user quota is read (a /tmp mounted with usrquota alone is the usual case)."""
    if not sys.platform.startswith("linux"):
        return None
    libc = ctypes.CDLL(None, use_errno=True)
    q_getquota, usrquota, quotactl_fd = 0x800007, 0, 443  # quotactl_fd(2): one number on every Linux arch
    dqblk = ctypes.create_string_buffer(72)  # struct if_dqblk
    fd = os.open(path, os.O_RDONLY)
    try:
        if libc.syscall(quotactl_fd, fd, ctypes.c_uint(q_getquota << 8 | usrquota),
                        ctypes.c_int(os.getuid()), dqblk) != 0:
            err = ctypes.get_errno()
            if err in NO_QUOTA:
                return None
            raise OSError(err, f"quotactl_fd on {path}: {os.strerror(err)}")
    finally:
        os.close(fd)
    hard, soft, used = struct.unpack("QQQ", dqblk.raw[:24])
    limit = (hard or soft) * 1024  # the limits are in 1 KiB blocks, the usage in bytes
    return max(limit - used, 0) if limit else None


def room(path):
    st = os.statvfs(path)
    free = st.f_bavail * st.f_frsize
    left = quota_left(path)
    return free if left is None else min(free, left)


def gib(n):
    return f"{n / GIB:.1f} GiB"
