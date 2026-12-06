import os
import json
import re
import urllib.parse
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

DISK = re.compile(r"disk[1-9][0-9]*\Z")


class JellycacheError(Exception):
    pass


def identifier(value):
    try:
        return uuid.UUID(value).hex
    except (TypeError, ValueError, AttributeError) as exc:
        raise JellycacheError("Jellyfin returned an invalid or missing ID") from exc


def absolute(value):
    if not isinstance(value, str) or any(ord(c) < 32 for c in value):
        raise JellycacheError("Invalid absolute path")
    path = PurePosixPath(value)
    if path.anchor != "/" or ".." in path.parts:
        raise JellycacheError(f"Invalid absolute path: {value!r}")
    return path


def relative(value):
    if not isinstance(value, str) or any(ord(c) < 32 for c in value):
        raise JellycacheError("Invalid relative path")
    path = PurePosixPath(value)
    if path.anchor or not path.parts or ".." in path.parts:
        raise JellycacheError(f"Invalid relative path: {value!r}")
    return path


@dataclass(frozen=True)
class Settings:
    url: str
    user_id: str
    jellyfin_root: PurePosixPath
    share_root: Path
    pool_root: Path
    state_dir: Path
    reserve: int

    @classmethod
    def load(cls, filename):
        raw = json.loads(filename.read_text(encoding="utf-8"))
        return cls.from_dict(raw)

    @classmethod
    def from_dict(cls, raw):
        if not isinstance(raw, dict):
            raise JellycacheError("Configuration must be a JSON object")
        raw_url = raw.get("jellyfin_url", "")
        if not isinstance(raw_url, str):
            raise JellycacheError("Set jellyfin_url to the Jellyfin HTTP(S) base URL")
        url = urllib.parse.urlsplit(raw_url)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username
                or url.password or url.query or url.fragment):
            raise JellycacheError("Set jellyfin_url to the Jellyfin HTTP(S) base URL")
        share = absolute(raw["share_root"])
        pool = absolute(raw["pool_root"])
        state = Path(absolute(raw["state_dir"]))
        if (share.parts[:3] != ("/", "mnt", "user") or len(share.parts) < 4
                or pool.parts[:2] != ("/", "mnt") or len(pool.parts) != len(share.parts)
                or pool.parts[2] in {"user", "user0", "disks", "remotes"}
                or DISK.fullmatch(pool.parts[2]) or share.parts[3:] != pool.parts[3:]):
            raise JellycacheError("Share and pool paths must match below /mnt/user and /mnt/<pool>")
        if state.is_relative_to(share) or state.is_relative_to(pool):
            raise JellycacheError("Keep state_dir outside the media library")
        reserve = raw.get("min_free_gib", 10)
        if isinstance(reserve, bool) or not isinstance(reserve, int) or reserve < 1:
            raise JellycacheError("min_free_gib must be an integer of at least 1")
        return cls(url.geturl().rstrip("/"), identifier(raw["jellyfin_user_id"]),
                   absolute(raw.get("jellyfin_media_root", "/data/media")),
                   Path(share), Path(pool), state, reserve * 1024 ** 3)

    @property
    def identity(self):
        return [self.url, self.user_id, str(self.jellyfin_root),
                str(self.share_root), str(self.pool_root)]


def media_writes_enabled():
    # A standalone host CLI is opt-in via --apply. Container images default
    # to preview, with read-only mounts as a separate kernel-enforced boundary.
    return os.environ.get("JELLYCACHE_WRITE_MODE", "apply") == "apply"
