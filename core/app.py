"""Keep the next five episodes of each Jellyfin Continue Watching series on an Unraid pool."""

import argparse
import contextlib
import os
import sys
from pathlib import Path

from core.config import JellycacheError, Settings, identifier, media_writes_enabled
from core.file_operations import CacheRun, Journal, JournalWriteError, Storage, run_lock
from core.jellyfin_api import Jellyfin


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="perform the moves (default: preview)")
    mode.add_argument("--dry-run", action="store_true", help="preview without writing anything")
    parser.add_argument("--series-id", help="restrict this run to one Jellyfin series ID")
    parser.add_argument("--restore-all", action="store_true", help="restore managed episodes, respecting playback")
    args = parser.parse_args(argv)
    try:
        if args.apply and not media_writes_enabled():
            raise JellycacheError("Media writes are disabled. Set JELLYCACHE_WRITE_MODE to apply in the container settings.")
        settings = Settings.load(args.config)
        series = identifier(args.series_id) if args.series_id else None
        api = Jellyfin(settings.url, os.environ.get("JELLYFIN_API_KEY"),
                       settings.user_id, settings.jellyfin_root)
        storage = Storage(settings)
        with run_lock(settings.state_dir) if args.apply else contextlib.nullcontext():
            journal = Journal(settings)
            desired = {} if args.restore_all else api.desired(series)
            if desired is None:
                return 0
            active = api.playback()
            print(f"{'APPLY' if args.apply else 'DRY RUN'}: {len(desired)} episode file(s) in Continue Watching windows")
            runner = CacheRun(settings, storage, journal, api, args.apply, series)
            runner.run(desired, active)
            return int(bool(runner.errors))
    except (OSError, ValueError, TypeError, KeyError, JellycacheError, JournalWriteError) as exc:
        print(f"jellycache: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("jellycache: interrupted; the next apply run will check the saved state", file=sys.stderr)
        return 130
