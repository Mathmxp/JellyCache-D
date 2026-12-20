"""Verified, journaled transfers between the Unraid array and NVMe pool."""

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

from core.config import DISK, JellycacheError, identifier, relative, media_writes_enabled
from core.jellyfin_api import Episode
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


def _rename_exclusive(src, dst):
    """Attempt the platform's atomic no-overwrite rename."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":  # allows testing on macOS
        result = libc.renamex_np(os.fsencode(src), os.fsencode(dst), 4)  # RENAME_EXCL
    elif hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, os.fsencode(src), -100, os.fsencode(dst), 1)
    else:
        raise OSError(errno.ENOSYS, "Exclusive rename is unavailable")
    if result:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(dst))


def finish_linked_rename(src, dst, expected):
    """Finish an interrupted exclusive link/unlink of a recorded regular file."""
    if expected is None or signature(src) != expected or signature(dst) != expected:
        return False
    if not os.path.samefile(src, dst):
        return False
    sync_dir(dst.parent)  # persist the surviving name before removing its alias
    src.unlink()
    sync_dir(src.parent)
    return True


def rename_new(src, dst):
    """Publish a regular file without replacing an existing destination.

    Unraid shfs can reject RENAME_NOREPLACE. Its exclusive hard-link operation
    supplies the same destination protection. The journal recovers a stop
    between publishing the link and unlinking the old name.
    """
    try:
        _rename_exclusive(src, dst)
    except OSError as exc:
        if exc.errno not in {errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP}:
            raise
        expected = signature(src)
        if expected is None:
            raise FileNotFoundError(src)
        os.link(src, dst, follow_symlinks=False)
        if not finish_linked_rename(src, dst, expected):
            raise JellycacheError("Files changed during exclusive link; retaining both names")
        return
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
            raise JellycacheError(f"Mount {path} is read-only. Set the array and pool mappings to Read/Write in the container settings.")


class Storage:
    def __init__(self, settings):
        self.share = settings.share_root
        self.pool = settings.pool_root
        self.pool_mount = Path(*self.pool.parts[:3])
        self.array_mount = Path("/mnt/user0")
        for mount in (Path("/mnt/user"), self.array_mount, self.pool_mount):
            if not mount.is_mount() or mount.is_symlink():
                raise JellycacheError(f"Required Unraid mount {mount} is not mounted. Check the container path mappings.")
        if not self.share.is_dir() or self.share.resolve() != self.share:
            raise JellycacheError("The merged library must be an existing path, without symlinks")
        if self.array_mount.stat().st_dev == self.pool_mount.stat().st_dev:
            raise JellycacheError("The array and pool mappings refer to the same filesystem")
        if media_writes_enabled():
            check_writable_mounts([self.array_mount, self.pool_mount])
        self.array = self.array_mount.joinpath(*self.share.parts[3:])

    def locate(self, rel):
        source, backup, _ = self.paths(rel, "user0")
        if signature(backup) is not None:
            raise JellycacheError(f"An unmanaged .jellycache backup exists for {rel}")
        if signature(source) is None:
            raise JellycacheError(f"Episode is absent from the array-only view: {rel}")
        return "user0", source

    def paths(self, rel, location):
        # Older journals record diskN. Resolve them through the same array-only
        # view and require the recorded identity or a verified original digest.
        if location != "user0" and not DISK.fullmatch(location):
            raise JellycacheError("Invalid recorded array location")
        source = confined(self.array, rel)
        cache = confined(self.pool, rel)
        return source, source.with_name(source.name + BACKUP_SUFFIX), cache

    def verify_array_identity(self, path, entry):
        actual = signature(path)
        if actual is None or actual == entry["source"]:
            return
        if not entry.get("sha256") or actual[1] != entry["source"][1]:
            raise JellycacheError("Array file identity changed; retaining both copies for inspection")
        # A FUSE mount can assign a different inode after a remount or rename.
        # Only the original content digest permits accepting that new inode.
        if checked_digest(path, actual)[0] != entry["sha256"]:
            raise JellycacheError("Array content differs from the original transfer")
        entry["source"] = actual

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
    sync_dir(dest.parent)


def checked_digest(path, expected):
    """Hash a stable regular file and return the change time of the verified inode."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or signature(path) != expected or before.st_ino != expected[0]:
            raise JellycacheError(f"File changed before verification: {path}")
        digest = hashlib.sha256()
        for data in iter(lambda: handle.read(CHUNK), b""):
            digest.update(data)
        if path.lstat().st_ctime_ns != before.st_ctime_ns or signature(path) != expected:
            raise JellycacheError(f"File changed during verification: {path}")
    return digest.hexdigest(), before.st_ctime_ns


def copy_verified(src, stage, target, expected):
    digest = hashlib.sha256()
    fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        original = os.fstat(fd)
        if not stat.S_ISREG(original.st_mode) or [original.st_ino, original.st_size, original.st_mtime_ns] != expected:
            raise JellycacheError(f"Source changed before copying: {src}")
        for data in iter(lambda: source.read(CHUNK), b""):
            target.write(data)
            digest.update(data)
        if os.fstat(fd).st_ctime_ns != original.st_ctime_ns or signature(src) != expected:
            raise JellycacheError(f"Source changed during copying: {src}")
        if os.geteuid() == 0:
            os.fchown(target.fileno(), original.st_uid, original.st_gid)
        os.fchmod(target.fileno(), original.st_mode & 0o777)
        target.flush()
        os.utime(target.fileno(), ns=(original.st_atime_ns, original.st_mtime_ns))
        os.fsync(target.fileno())
    snapshot = signature(stage)
    if (not snapshot or snapshot[0] != os.fstat(target.fileno()).st_ino or snapshot[1] != expected[1]
            or checked_digest(stage, snapshot)[0] != digest.hexdigest()
            or src.lstat().st_ctime_ns != original.st_ctime_ns or signature(src) != expected):
        raise JellycacheError(f"Copy verification failed: {src}")
    return snapshot, digest.hexdigest()


class JournalWriteError(RuntimeError):
    """Stop the whole run when durable intent or exclusions cannot be saved."""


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
                    or not isinstance(entry.get("disk"), str)
                    or (entry["disk"] != "user0" and not DISK.fullmatch(entry["disk"]))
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
            if "sha256" in entry and not re.fullmatch(r"[a-f0-9]{64}", str(entry["sha256"])):
                raise JellycacheError(f"Invalid digest for {name!r}")
            self.entries[rel] = entry

    def save(self):
        try:
            atomic_write(self.path, json.dumps({"version": 1, "settings": self.settings.identity,
            "episodes": {str(key): value for key, value in self.entries.items()}}, indent=2) + "\n")
        except OSError as exc:
            raise JournalWriteError(f"Unable to save the transfer journal: {exc}") from exc
        self.update_exclusions()

    def update_exclusions(self):
        files = {str(self.settings.pool_root / rel) for rel in self.pool_exclusions}
        for rel, entry in self.entries.items():
            cache = self.settings.pool_root / rel
            files.add(str(cache))
            if entry["phase"] in {"caching", "restoring"}:
                files.add(str(cache.with_name(entry["stage"])))
        contents = "".join(line + "\n" for line in sorted(files))
        try:
            if not self.exclusions.is_file() or self.exclusions.read_text() != contents:
                atomic_write(self.exclusions, contents)
        except OSError as exc:
            raise JournalWriteError(f"Unable to save Mover exclusions: {exc}") from exc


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
            try:
                if entry["phase"] != "cached" or rel not in desired or signature(confined(self.storage.pool, rel)) is None:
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
        with stage.open("xb") as target:
            entry["stage_inode"] = os.fstat(target.fileno()).st_ino
            self.journal.save()  # only this inode belongs to the in-progress transfer
            entry["copy"], entry["sha256"] = copy_verified(source, stage, target, original)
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
        self.storage.verify_array_identity(backup, entry)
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
        stage = cache.with_name(entry["stage"])
        if entry["phase"] == "caching":
            finish_linked_rename(stage, cache, entry["copy"])
        # Revalidate legacy direct-disk entries and FUSE inode changes before
        # comparing the restart state. The whole update is saved before I/O.
        previous_identity = entry["source"]
        if signature(source) is None:
            self.storage.verify_array_identity(backup, entry)
        elif signature(backup) is None or os.path.samefile(source, backup):
            self.storage.verify_array_identity(source, entry)
        if entry["source"] != previous_identity:
            self.journal.save()
        if entry["phase"] == "caching" and entry["copy"] is not None and signature(cache) == entry["copy"]:
            finish_linked_rename(source, backup, entry["source"])
        elif entry["phase"] == "restoring":
            finish_linked_rename(backup, source, entry["source"])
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
                    entry["phase"] = "restoring"
                    self.journal.save()
                    return self.manage(rel, entry, wanted, active)
                if staged is not None:
                    if (entry["copy"] is None and staged[0] != entry.get("stage_inode")
                            or entry["copy"] is not None and staged != entry["copy"]):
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
        if entry["phase"] == "cached":
            if normal is not None or archived != entry["source"] or pooled not in (None, entry["copy"]):
                raise JellycacheError("Managed files changed or went missing; leaving them in place")
            entry["phase"] = "restoring"
            self.journal.save()
        stage = cache.with_name(entry["stage"])
        if archived == entry["source"] and normal is None and pooled in (None, entry["copy"]):
            if pooled is None and (not entry.get("sha256") or checked_digest(backup, entry["source"])[0] != entry["sha256"]):
                raise JellycacheError("Cannot confirm the remaining array backup")
            rename_new(backup, source)
            self.storage.verify_array_identity(source, entry)
            self.journal.save()
        elif not (archived is None and normal == entry["source"] and pooled in (None, entry["copy"])):
            raise JellycacheError("Unexpected files after interrupted restore; leaving them in place")
        self.storage.assert_visible(rel, entry["source"])
        if finish_linked_rename(cache, stage, entry["copy"]):
            pooled = None
        staged = signature(stage)
        if pooled is not None:
            if staged is not None or signature(cache) != entry["copy"]:
                raise JellycacheError("Unexpected NVMe copy or staging file during restore")
            # Move the exact directory entry out of the media namespace before
            # inspecting it. A replacement at the public path is never unlinked.
            rename_new(cache, stage)
            staged = signature(stage)
        if staged is not None:
            try:
                if staged != entry["copy"]:
                    raise JellycacheError("NVMe file identity changed during restore")
                array_hash, array_ctime = checked_digest(source, entry["source"])
                pool_hash, pool_ctime = checked_digest(stage, entry["copy"])
                if array_hash != pool_hash or array_hash != entry.get("sha256", array_hash):
                    raise JellycacheError("Content verification failed; retaining both files")
                self.mover_check()
                if self.api.playback().protects(episode):
                    raise JellycacheError("Playback started during verification; retry next run")
                self.storage.assert_visible(rel, entry["source"])
                if (source.lstat().st_ctime_ns != array_ctime or signature(source) != entry["source"]
                        or stage.lstat().st_ctime_ns != pool_ctime or signature(stage) != staged
                        or signature(cache) is not None):
                    raise JellycacheError("Files changed during restore; retaining both files")
            except (OSError, JellycacheError):
                if signature(cache) is None:
                    rename_new(stage, cache)
                raise
            stage.unlink()
            sync_dir(stage.parent)
        elif signature(source) != entry["source"]:
            raise JellycacheError("Restored array file could not be verified")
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
