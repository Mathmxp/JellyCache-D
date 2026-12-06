"""Verified, journaled cache and restore operations on physical Unraid mounts."""

import contextlib
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import uuid
from pathlib import Path

from core.config import DISK, JellycacheError, identifier, relative
from core.jellyfin_api import Episode
from core.unraid_mounts import INVENTORY, REFRESH, validate_array_bindings
from core.system_utils import cleanup_empty_parent_folders

BACKUP_SUFFIX = ".jellycache"
CHUNK = 4 * 1024 * 1024
STAGE = re.compile(r"\.jellycache-[0-9a-f]{32}\.partial\Z")
MOVER_NAMES = {b"mover", b"mover.old", b"age_mover", b"age_mover.old", b"move"}


def signature(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise JellycacheError(f"Not a regular file: {path}")
    return [info.st_ino, info.st_size, info.st_mtime_ns]


def confined(root, rel):
    path = root / rel
    if path.resolve() != path:
        raise JellycacheError(f"Symlinks are not supported in media paths: {path}")
    return path


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path, contents):
    fd, name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(contents)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
        sync_dir(path.parent)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)


def rename_new(src, dst):
    """Rename atomically without overwriting an existing file (Linux/Unraid)."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":  # allows testing on macOS
        result = libc.renamex_np(os.fsencode(src), os.fsencode(dst), 4)  # RENAME_EXCL
    elif hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, os.fsencode(src), -100, os.fsencode(dst), 1)
    else:
        raise JellycacheError("The system does not provide a no-overwrite rename")
    if result:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(dst))
    sync_dir(dst.parent)


def mover_idle():
    for proc in Path(os.environ.get("JELLYCACHE_HOST_PROC", "/proc")).iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            args = (proc / "cmdline").read_bytes().split(b"\x00")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        args = args[:2] if args[0].rsplit(b"/", 1)[-1] in (b"sh", b"bash") else args[:1]
        if any(arg.rsplit(b"/", 1)[-1] in MOVER_NAMES for arg in args):
            raise JellycacheError("Unraid Mover is active; try again after it finishes")


def check_writable_mounts(paths):
    for path in paths:
        if os.statvfs(path).f_flag & os.ST_RDONLY:
            raise JellycacheError(f"Mount {path} is read-only. {REFRESH}")


class Storage:
    def __init__(self, settings):
        self.share = settings.share_root
        self.pool = settings.pool_root
        mount = Path(*self.pool.parts[:3])
        suffix = self.share.parts[3:]
        if not Path("/mnt/user").is_mount() or not mount.is_mount():
            raise JellycacheError("The Unraid merged share or configured NVMe pool is not mounted")
        if not self.share.is_dir() or self.share.resolve() != self.share:
            raise JellycacheError("The merged library must be an existing path, without symlinks")
        self.pool_mount = mount
        self.disks = {}
        for disk in sorted(Path("/mnt").iterdir()):
            if DISK.fullmatch(disk.name) and disk.is_mount() and not disk.is_symlink():
                self.disks[disk.name] = disk.joinpath(*suffix)
        # Docker mounts /mnt recursively read-only, exposing the full disk
        # inventory, then overlays writable binds for the pool and each disk.
        host_proc = os.environ.get("JELLYCACHE_HOST_PROC")
        if host_proc:
            disk_mounts = [Path("/mnt") / name for name in self.disks]
            validate_array_bindings(disk_mounts, Path(host_proc), os.environ.get(INVENTORY))
            check_writable_mounts([mount, *disk_mounts])
        if not self.disks:
            raise JellycacheError("No mounted Unraid array data disks were found")
        pool_device = mount.stat().st_dev
        if any((Path("/mnt") / name).stat().st_dev == pool_device for name in self.disks):
            raise JellycacheError("The pool and array mounts must refer to different filesystems")

    def locate(self, rel):
        found = []
        for disk, root in self.disks.items():
            path = confined(root, rel)
            if signature(path) is not None:
                found.append((disk, path))
            if signature(path.with_name(path.name + BACKUP_SUFFIX)) is not None:
                raise JellycacheError(f"An unmanaged .jellycache backup exists for {rel}")
        if len(found) != 1:
            raise JellycacheError(f"Expected one array copy of {rel}, found {len(found)}")
        return found[0]

    def paths(self, rel, disk):
        if disk not in self.disks:
            raise JellycacheError(f"Recorded array disk {disk} is unavailable")
        source = confined(self.disks[disk], rel)
        cache = confined(self.pool, rel)
        return source, source.with_name(source.name + BACKUP_SUFFIX), cache

    def assert_visible(self, rel, expected):
        visible = signature(confined(self.share, rel))
        if expected is None or visible is None or visible[1:] != expected[1:]:
            raise JellycacheError(f"The expected episode is not visible through the merged share: {rel}")


def new_parents(dest, src):
    if dest.is_dir():
        return
    new_parents(dest.parent, src.parent)
    info = src.stat()
    try:
        dest.mkdir(mode=stat.S_IMODE(info.st_mode))
    except FileExistsError:
        if not dest.is_dir() or dest.is_symlink():
            raise
        return
    if os.geteuid() == 0:
        os.chown(dest, info.st_uid, info.st_gid)
    os.chmod(dest, stat.S_IMODE(info.st_mode))


def copy_verified(src, stage, expected):
    digest = hashlib.sha256()
    with src.open("rb") as source, stage.open("xb") as target:
        original = os.fstat(source.fileno())
        if [original.st_ino, original.st_size, original.st_mtime_ns] != expected:
            raise JellycacheError(f"Source changed before copying: {src}")
        for data in iter(lambda: source.read(CHUNK), b""):
            target.write(data)
            digest.update(data)
        after = os.fstat(source.fileno())
        if after.st_ctime_ns != original.st_ctime_ns or signature(src) != expected:
            raise JellycacheError(f"Source changed during copying: {src}")
        if os.geteuid() == 0:
            os.fchown(target.fileno(), original.st_uid, original.st_gid)
        os.fchmod(target.fileno(), stat.S_IMODE(original.st_mode))
        target.flush()
        os.utime(target.fileno(), ns=(original.st_atime_ns, original.st_mtime_ns))
        os.fsync(target.fileno())
    with stage.open("rb") as check:
        result = hashlib.sha256()
        for data in iter(lambda: check.read(CHUNK), b""):
            result.update(data)
    if signature(stage)[1] != expected[1] or result.digest() != digest.digest():
        raise JellycacheError(f"Copy verification failed: {src}")
    return signature(stage)


class Journal:
    def __init__(self, settings):
        self.settings = settings
        self.path = settings.state_dir / "state.json"
        self.exclusions = settings.state_dir / "mover-exclusions.txt"
        self.entries = {}
        self.pool_exclusions = set()
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        if (not isinstance(state, dict) or state.get("version") != 1
                or (state.get("episodes") and state.get("settings") != settings.identity)
                or not isinstance(state.get("episodes"), dict)):
            raise JellycacheError("State does not match this configuration; keep the old state for recovery")
        for name, entry in state["episodes"].items():
            rel = relative(name)
            if (str(rel) != name or not isinstance(entry, dict)
                    or not isinstance(entry.get("disk"), str) or not DISK.fullmatch(entry["disk"])
                    or entry.get("phase") not in {"caching", "cached", "restoring"}
                    or not isinstance(entry.get("stage"), str) or not STAGE.fullmatch(entry["stage"])):
                raise JellycacheError(f"Invalid journal entry for {name!r}")
            identifier(entry.get("id"))
            identifier(entry.get("series"))
            for field in ("source", "copy"):
                value = entry.get(field)
                if field == "copy" and value is None and entry["phase"] == "caching":
                    continue
                if (not isinstance(value, list) or len(value) != 3
                        or any(type(part) is not int for part in value)):
                    raise JellycacheError(f"Invalid file signature in journal for {name!r}")
            self.entries[rel] = entry

    def save(self):
        atomic_write(self.path, json.dumps({"version": 1, "settings": self.settings.identity,
            "episodes": {str(key): value for key, value in self.entries.items()}}, indent=2) + "\n")
        self.update_exclusions()

    def update_exclusions(self):
        files = {str(self.settings.pool_root / rel) for rel in self.pool_exclusions}
        for rel, entry in self.entries.items():
            cache = self.settings.pool_root / rel
            files.add(str(cache))
            if entry["phase"] == "caching":
                files.add(str(cache.with_name(entry["stage"])))
        atomic_write(self.exclusions, "".join(line + "\n" for line in sorted(files)))


class CacheRun:
    def __init__(self, settings, storage, journal, api, apply=False, series=None,
                 mover_check=mover_idle):
        self.settings, self.storage, self.journal, self.api = settings, storage, journal, api
        self.apply, self.series, self.mover_check = apply, series, mover_check
        self.errors = 0

    def plan(self, desired, active):
        for rel, entry in self.journal.entries.items():
            if self.series and entry["series"] != self.series:
                continue
            episode = Episode(entry["id"], entry["series"], rel)
            if entry["phase"] != "cached":
                print(f"WOULD RECOVER ({entry['phase']}): {rel}")
            elif rel not in desired:
                print(f"{'HOLD (playing)' if active.protects(episode) else 'WOULD RESTORE'}: {rel}")
        for rel, episode in desired.items():
            try:
                cache = confined(self.storage.pool, rel)
                if rel in self.journal.entries:
                    present = signature(cache) is not None
                    print(f"{'KEEP' if present else 'CHECK STATE'}: {rel}")
                elif signature(cache) is not None:
                    print(f"ALREADY ON NVME (unmanaged): {rel}")
                elif episode.id in active.ids or rel in active.paths:
                    print(f"HOLD (playing): {rel}")
                else:
                    if self.candidate(rel):
                        print(f"WOULD CACHE: {rel}")
            except (OSError, JellycacheError) as exc:
                self.problem(rel, exc)

    def problem(self, rel, exc):
        self.errors += 1
        print(f"SKIP {rel}: {exc}", file=sys.stderr)

    def run(self, desired, active):
        if not self.apply:
            self.plan(desired, active)
            return
        self.mover_check()
        # Protect desired files already on the pool without assuming ownership of them.
        for rel in desired:
            try:
                if rel not in self.journal.entries and signature(confined(self.storage.pool, rel)) is not None:
                    self.journal.pool_exclusions.add(rel)
            except (JellycacheError, OSError):
                continue  # Report it in the normal per-episode pass below.
        if self.series:
            # A scoped run cannot recompute the other series' unmanaged exclusions.
            try:
                previous = self.journal.exclusions.read_text().splitlines()
            except FileNotFoundError:
                previous = []
            for name in previous:
                path = Path(name)
                if path.is_relative_to(self.storage.pool):
                    rel = relative(str(path.relative_to(self.storage.pool)))
                    if rel not in self.journal.entries and not STAGE.fullmatch(path.name):
                        self.journal.pool_exclusions.add(rel)
        self.journal.update_exclusions()
        for rel, entry in list(self.journal.entries.items()):
            if self.series and entry["series"] != self.series:
                continue
            if entry["phase"] != "cached" or rel not in desired:
                try:
                    self.manage(rel, entry, rel in desired, active)
                except (OSError, JellycacheError) as exc:
                    self.problem(rel, exc)
        for rel, episode in desired.items():
            try:
                cache = confined(self.storage.pool, rel)
                if rel in self.journal.entries:
                    entry = self.journal.entries[rel]
                    if entry["phase"] == "cached" and signature(cache) != entry["copy"]:
                        raise JellycacheError("Managed NVMe copy changed or is missing; check the array backup")
                    print(f"KEEP ({entry['phase']}): {rel}")
                elif signature(cache) is not None:
                    print(f"ALREADY ON NVME (unmanaged): {rel}")
                elif episode.id in active.ids or rel in active.paths:
                    print(f"HOLD (playing): {rel}")
                else:
                    self.cache(episode)
            except (OSError, JellycacheError) as exc:
                self.problem(rel, exc)

    def candidate(self, rel):
        disk, _ = self.storage.locate(rel)
        source, backup, cache = self.storage.paths(rel, disk)
        original = signature(source)
        if original is None or source.stat().st_nlink > 1:
            raise JellycacheError("Array file is missing or has multiple hard links")
        self.storage.assert_visible(rel, original)
        if shutil.disk_usage(self.storage.pool_mount).free - original[1] < self.settings.reserve:
            print(f"SKIP (NVMe free-space reserve): {rel}")
            return
        return disk, source, backup, cache, original

    def cache(self, episode):
        rel = episode.rel
        self.mover_check()
        candidate = self.candidate(rel)
        if candidate is None:
            return
        disk, source, backup, cache, original = candidate
        new_parents(cache.parent, source.parent)
        stage = cache.with_name(f".jellycache-{uuid.uuid4().hex}.partial")
        entry = {"id": episode.id, "series": episode.series, "disk": disk, "phase": "caching",
                 "stage": stage.name, "source": original, "copy": None}
        self.journal.entries[rel] = entry
        self.journal.save()  # persist intent and exclude both names before writing media
        entry["copy"] = copy_verified(source, stage, original)
        self.journal.save()  # capture the verified NVMe inode before publishing it
        self.mover_check()
        active = self.api.playback()
        if episode.id in active.ids or rel in active.paths:
            print(f"HOLD (started playing): {rel}")
            return
        if signature(source) != original or signature(backup) is not None:
            raise JellycacheError("Array file changed before publishing; leaving it in place")
        rename_new(stage, cache)
        self.commit_cache(rel, entry, source, backup, cache)

    def commit_cache(self, rel, entry, source, backup, cache):
        if signature(cache) != entry["copy"] or signature(source) != entry["source"]:
            raise JellycacheError("The files changed before archiving the array original")
        self.mover_check()
        rename_new(source, backup)
        try:
            self.storage.assert_visible(rel, entry["copy"])
        except (OSError, JellycacheError):
            rename_new(backup, source)
            raise
        entry["phase"] = "cached"
        self.journal.save()
        print(f"CACHED: {rel}")

    def manage(self, rel, entry, wanted, active):
        episode = Episode(entry["id"], entry["series"], rel)
        if active.protects(episode) or self.api.playback().protects(episode):
            print(f"HOLD (series playing): {rel}")
            return
        self.mover_check()
        source, backup, cache = self.storage.paths(rel, entry["disk"])
        normal, archived, pooled = map(signature, (source, backup, cache))
        if entry["phase"] == "caching":
            stage = cache.with_name(entry["stage"])
            staged = signature(stage)
            if normal is None and archived == entry["source"] and pooled == entry["copy"] and pooled:
                if staged is not None:
                    raise JellycacheError("Both a published and temporary NVMe copy exist")
                self.storage.assert_visible(rel, pooled)
                entry["phase"] = "cached"
                self.journal.save()
                if wanted:
                    return
            elif normal == entry["source"] and archived is None:
                if pooled is not None:
                    if pooled != entry["copy"] or staged is not None:
                        raise JellycacheError("Unexpected NVMe files after interrupted caching")
                    if wanted:
                        self.commit_cache(rel, entry, source, backup, cache)
                        return
                    cache.unlink()
                    sync_dir(cache.parent)
                if staged is not None:
                    if entry["copy"] is not None and staged != entry["copy"]:
                        raise JellycacheError("The temporary NVMe file was modified")
                    stage.unlink()
                    sync_dir(stage.parent)
                del self.journal.entries[rel]
                self.journal.save()
                print(f"RECOVERED incomplete copy: {rel}")
                return
            else:
                raise JellycacheError("Unexpected files after interrupted caching; leaving them in place")

        # A Jellyfin refresh can produce a different ID for a file. The path is
        # what we manage; we restore only when it is outside the desired window.
        for disk, root in self.storage.disks.items():
            if disk != entry["disk"] and signature(confined(root, rel)) is not None:
                raise JellycacheError(f"Another array copy exists on {disk}")
        if entry["phase"] == "cached":
            if normal is not None or archived != entry["source"] or pooled != entry["copy"]:
                raise JellycacheError("Managed files changed or went missing; leaving them in place")
            entry["phase"] = "restoring"
            self.journal.save()
        if archived == entry["source"] and normal is None and pooled == entry["copy"]:
            rename_new(backup, source)
        elif not (archived is None and normal == entry["source"] and pooled in (None, entry["copy"])):
            raise JellycacheError("Unexpected files after interrupted restore; leaving them in place")
        if signature(source) != entry["source"]:
            raise JellycacheError("Restored array file could not be verified")
        self.storage.assert_visible(rel, entry["source"])
        if pooled is not None:
            if signature(cache) != entry["copy"]:
                raise JellycacheError("NVMe copy changed during restore; leaving it in place")
            cache.unlink()
            sync_dir(cache.parent)
        del self.journal.entries[rel]
        self.journal.save()
        cleanup_empty_parent_folders(str(cache), str(self.storage.pool))
        print(f"RESTORED: {rel}")


@contextlib.contextmanager
def run_lock(directory):
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (directory / "run.lock").open("a", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES):
                raise JellycacheError("Another jellycache run is active") from exc
            raise
        yield
