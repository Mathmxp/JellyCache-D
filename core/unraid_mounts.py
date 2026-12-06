"""Read the mounted Unraid array disks from a Linux mount namespace."""

import os
from pathlib import Path

from core.config import DISK, JellycacheError

INVENTORY = "JELLYCACHE_ARRAY_DISKS"
REFRESH = ("Rerun install-unraid.sh on the Unraid host using the original installation mode. "
           "For Docker-tab installations, reapply the generated template.")


def array_mounts(lines):
    """Return canonical data-disk paths and their device IDs in disk-number order."""
    mounts = {}
    for line in lines:
        # mountinfo escapes whitespace inside paths. Only /mnt/diskN can match.
        fields = line.split()
        path = Path(fields[4])
        if path.parent == Path("/mnt") and DISK.fullmatch(path.name):
            major, minor = fields[2].split(":")
            mounts[path] = os.makedev(int(major), int(minor))
    return dict(sorted(mounts.items(), key=lambda item: int(item[0].name[4:])))


def validate_array_bindings(visible, host_proc, configured, mountinfo=None):
    """Stop before media I/O if the running container has stale disk bindings."""
    visible = set(visible)
    host = None
    try:
        if mountinfo or host_proc:
            source_path = Path(mountinfo) if mountinfo else host_proc / "1/mountinfo"
            with source_path.open() as source:
                host = array_mounts(source)
    except PermissionError:
        if mountinfo:
            raise JellycacheError("Cannot verify the host array mount inventory")
        # Some kernels restrict access to PID 1's mountinfo. The recursive
        # slave bind of /mnt still exposes host mount events to this container.
        pass

    actual = set(host) if host is not None else visible
    if configured is not None:
        names = configured.split(",")
        if not all(DISK.fullmatch(name) for name in names):
            raise JellycacheError(f"Invalid generated array disk list. {REFRESH}")
        expected = {Path("/mnt") / name for name in names}
        added = actual - expected
        removed = expected - actual
        if added or removed:
            details = []
            if added:
                details.append("New array disks need writable mappings: " + ", ".join(map(str, sorted(added))))
            if removed:
                details.append("Previously mapped disks are no longer mounted: " + ", ".join(map(str, sorted(removed))))
            raise JellycacheError(". ".join(details) + ". " + REFRESH)
    if host is not None:
        mismatch = actual ^ visible
        for path in actual & visible:
            if path.stat().st_dev != host[path]:
                mismatch.add(path)
        if mismatch:
            paths = ", ".join(map(str, sorted(mismatch)))
            raise JellycacheError(f"Host and container array mounts differ at {paths}. {REFRESH}")
