"""Test Jellyfin's HTTP contract and the actual file lifecycle on temp storage."""

import contextlib
import errno
import io
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from core import file_operations as files, jellyfin_api
from core.config import JellycacheError, Settings
from core.jellyfin_api import Jellyfin


def key(n):
    return f"{n:032x}"


class LocalStorage(files.Storage):
    """Simulate the merged view; the rest uses real local file operations."""

    def __init__(self, base):
        self.share = base / "merged"
        self.pool = self.pool_mount = base / "pool"
        self.disks = {"disk1": base / "disk1"}
        self.array = self.disks["disk1"]
        for path in (self.share, self.pool, *self.disks.values()):
            path.mkdir()

    def assert_visible(self, rel, expected):
        pool = files.signature(self.pool / rel)
        array = files.signature(self.disks["disk1"] / rel)
        self.assert_signature(pool or array, expected)

    @staticmethod
    def assert_signature(actual, expected):
        if actual is None or actual[1:] != expected[1:]:
            raise JellycacheError("File would be missing from the merged share")


class IntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                fixture = self.server.fixture
                url = urlsplit(self.path)
                query = parse_qs(url.query)
                if 'Token="fake-key"' not in self.headers.get("Authorization", ""):
                    self.send_error(401)
                    return
                fixture.calls.append((url.path, query))
                if url.path == "/jellyfin/Users":
                    if fixture.fail_users:
                        self.send_error(503)
                        return
                    payload = fixture.users
                elif url.path == "/jellyfin/Shows/NextUp":
                    payload = {"Items": [fixture.episodes[i] for i in fixture.next_up],
                               "TotalRecordCount": len(fixture.next_up)}
                elif url.path == "/jellyfin/UserItems/Resume":
                    if fixture.fail_resume:
                        self.send_error(503)
                        return
                    items = [fixture.episodes[i] for i in fixture.resume]
                    start = int(query["startIndex"][0])
                    limit = int(query["limit"][0])
                    payload = {"Items": items[start:start + limit], "TotalRecordCount": len(items)}
                elif url.path.endswith("/Episodes"):
                    if fixture.fail_episodes:
                        self.send_error(503)
                        return
                    series = url.path.split("/")[-2]
                    listing = [item for item in fixture.episodes if item["SeriesId"] == series]
                    start = next((i for i, item in enumerate(listing)
                                  if item["Id"] == query["startItemId"][0]), len(listing))
                    limit = int(query["limit"][0])
                    payload = {"Items": listing[start:start + limit], "TotalRecordCount": len(listing) - start}
                elif url.path == "/jellyfin/Sessions":
                    if fixture.fail_sessions:
                        self.send_error(503)
                        return
                    payload = fixture.sessions
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.storage = LocalStorage(self.base)
        self.settings = Settings(f"http://127.0.0.1:{self.server.server_port}/jellyfin", key(21),
                                    PurePosixPath("/data/media"), self.storage.share,
                                    self.storage.pool, self.base / "state", 1)
        self.api = Jellyfin(self.settings.url, "fake-key", self.settings.user_id, self.settings.jellyfin_root)
        self.server.fixture = self
        self.calls, self.episodes, self.sessions = [], [], []
        self.fail_episodes = self.fail_sessions = self.fail_resume = False
        self.resume = [0]
        self.next_up = [6]
        self.fail_users = False
        self.users = [{"Id": self.settings.user_id, "Name": "mathmxp", "Policy": {"IsDisabled": False}}]
        for i, (show, number) in enumerate((("A", "S01E09"), ("A", "S01E10"), ("A", "S02E01"),
                                            ("A", "S02E02"), ("A", "S02E03"), ("A", "S02E04"),
                                            ("B", "S01E01"), ("B", "S01E02"))):
            season = number[:3]
            name = f"TV/{show}/{season}/{number}.mkv"
            self.episodes.append({"Id": key(i + 1), "SeriesId": key(11 if show == "A" else 12),
                                  "Type": "Episode", "Path": f"/data/media/{name}"})
            path = self.storage.disks["disk1"] / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(f"video {i}".encode())

    def rel(self, index):
        return self.api.media_path(self.episodes[index]["Path"])

    def run_job(self, apply=True, series=None):
        if apply:
            self.settings.state_dir.mkdir(exist_ok=True)
        journal = files.Journal(self.settings)
        job = files.CacheRun(self.settings, self.storage, journal, self.api,
                          apply, series, mover_check=lambda: None)
        desired = self.api.desired(series)
        if desired is not None:
            job.run(desired, self.api.playback())
        return job

    def test_window_starts_at_continue_watching_and_uses_jellyfin_order_across_seasons(self):
        self.resume = [0, 6]
        with patch.object(jellyfin_api, "PAGE", 1):
            desired = self.api.desired()
        self.assertEqual(list(desired), [self.rel(i) for i in (0, 1, 2, 3, 4, 6, 7)])
        self.assertEqual(list(self.api.desired(key(12))), [self.rel(6), self.rel(7)])
        next_calls = [query for path, query in self.calls if path.endswith("/Resume")]
        self.assertEqual([q["startIndex"] for q in next_calls[:2]], [["0"], ["1"]])
        self.assertTrue(all(q["userId"] == [self.settings.user_id] for q in next_calls))

    def test_username_resolves_case_insensitively_to_one_enabled_user(self):
        self.assertEqual(self.api.resolve_username(" MathMxP "), (self.settings.user_id, "mathmxp"))
        self.users.append({**self.users[0], "Id": key(999), "Name": "MATHMXP"})
        with self.assertRaisesRegex(JellycacheError, "exactly one"):
            self.api.resolve_username("mathmxp")

    def test_disabled_or_missing_username_is_rejected(self):
        with self.assertRaisesRegex(JellycacheError, "exactly one"):
            self.api.resolve_username("missing")
        self.users[0]["Policy"]["IsDisabled"] = True
        with self.assertRaisesRegex(JellycacheError, "disabled"):
            self.api.resolve_username("mathmxp")

    def test_settings_save_resolves_username_and_failure_keeps_previous_config(self):
        from fastapi.testclient import TestClient
        from web.main import create_app
        app = create_app(self.base / "dashboard")
        data = {"jellyfin_url": self.settings.url, "jellyfin_username": "MathMxP",
                "share_root": "/mnt/user/data/media", "pool_root": "/mnt/cache/data/media",
                "jellyfin_media_root": "/data/media", "min_free_gib": 10}
        with patch.dict(os.environ, {"JELLYCACHE_PASSWORD": "testing", "JELLYFIN_API_KEY": "fake-key"}):
            with TestClient(app) as client:
                client.auth = ("admin", "testing")
                import re
                token = re.search(r'name="token" value="([^"]+)"', client.get("/settings").text)[1]
                response = client.post("/settings", data={**data, "token": token})
                self.assertEqual(response.status_code, 200)
                saved = app.state.service.settings()
                self.assertEqual(saved["jellyfin_user_id"], self.settings.user_id)
                self.assertEqual(saved["jellyfin_username"], "mathmxp")
                before = app.state.service.config.read_bytes()
                self.fail_users = True
                self.assertEqual(client.post("/settings", data={**data, "token": token}).status_code, 400)
                self.assertEqual(app.state.service.config.read_bytes(), before)
                self.assertNotIn("fake-key", before.decode())

    def test_next_up_only_series_are_excluded(self):
        desired = self.api.desired()
        self.assertEqual(list(desired), [self.rel(i) for i in range(5)])
        self.assertFalse(any(path.endswith("/NextUp") for path, _ in self.calls))
        resume_query = self.calls[0][1]
        self.assertEqual(resume_query["includeItemTypes"], ["Episode"])
        self.assertEqual(resume_query["excludeActiveSessions"], ["false"])

    def test_multiple_unfinished_episodes_start_at_most_recent_for_each_show(self):
        self.resume = [1, 0, 6]
        desired = self.api.desired()
        self.assertEqual(list(desired), [self.rel(i) for i in (1, 2, 3, 4, 5, 6, 7)])

    def test_resume_outage_retains_managed_files(self):
        self.run_job()
        _, backup, cache = self.storage.paths(self.rel(0), "user0")
        original = cache.read_bytes()
        self.fail_resume = True
        with self.assertRaisesRegex(JellycacheError, "HTTP 503"):
            self.run_job()
        self.assertEqual(cache.read_bytes(), original)
        self.assertEqual(backup.read_bytes(), original)

    def test_alternate_version_uses_resume_file_and_four_successors(self):
        anchor = {**self.episodes[0], "Id": key(321), "ParentIndexNumber": 1, "IndexNumber": 9}
        canonical = {**self.episodes[0], "ParentIndexNumber": 1, "IndexNumber": 9}
        listing = [canonical, *self.episodes[1:6]]
        with patch.object(self.api, "get", side_effect=[
            {"Items": [anchor], "TotalRecordCount": 1},
            {"Items": [], "TotalRecordCount": 0},
            {"Items": listing, "TotalRecordCount": 6},
        ]):
            desired = self.api.desired()
        self.assertEqual(list(desired), [self.rel(i) for i in range(5)])
        self.assertEqual(desired[self.rel(0)].id, anchor["Id"])

    def test_preexisting_pool_episode_is_excluded_then_released(self):
        self.resume = [6]
        path = self.storage.pool / self.rel(6)
        path.parent.mkdir(parents=True)
        path.write_bytes(b"existing file")
        self.run_job()
        journal = files.Journal(self.settings)
        self.assertIn(str(path), journal.exclusions.read_text().splitlines())
        self.assertNotIn(self.rel(6), journal.entries)
        self.resume = []
        self.run_job()
        self.assertEqual(path.read_bytes(), b"existing file")
        self.assertNotIn(str(path), journal.exclusions.read_text().splitlines())

    def test_preview_does_not_move_or_create_state(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.run_job(apply=False)
        self.assertEqual(output.getvalue().count("WOULD CACHE:"), 5)
        self.assertFalse(self.settings.state_dir.exists())
        self.assertFalse(list(self.storage.pool.rglob("*")))
        self.assertTrue((self.storage.disks["disk1"] / self.rel(0)).is_file())

    def test_window_advances_and_leaves_unmanaged_pool_files_alone(self):
        rel = self.rel(0)
        source, backup, cache = self.storage.paths(rel, "disk1")
        old_bytes = source.read_bytes()
        unmanaged = self.storage.pool / self.rel(7)
        unmanaged.parent.mkdir(parents=True)
        unmanaged.write_bytes(b"unmanaged")
        self.assertEqual(self.run_job().errors, 0)
        self.assertFalse(source.exists())
        self.assertEqual(backup.name, source.name + ".jellycache")
        self.assertEqual(backup.read_bytes(), old_bytes)
        self.assertEqual(cache.read_bytes(), old_bytes)
        self.assertIn(str(cache), files.Journal(self.settings).exclusions.read_text().splitlines())
        self.resume = [1]
        self.assertEqual(self.run_job().errors, 0)
        self.assertEqual(source.read_bytes(), old_bytes)
        self.assertFalse(backup.exists())
        self.assertFalse(cache.exists())
        self.assertTrue((self.storage.pool / self.rel(5)).is_file())
        self.assertEqual(unmanaged.read_bytes(), b"unmanaged")
        journal = files.Journal(self.settings)
        self.assertNotIn(str(cache), journal.exclusions.read_text().splitlines())
        self.assertEqual(len(journal.entries), 5)

    def test_playing_series_blocks_restore_but_not_prefetch(self):
        self.assertEqual(self.run_job().errors, 0)
        self.resume = [1]
        self.sessions = [{"NowPlayingItem": {**self.episodes[0], "Path": None}}]
        self.assertEqual(self.run_job().errors, 0)
        self.assertTrue((self.storage.pool / self.rel(0)).exists())
        self.assertTrue((self.storage.pool / self.rel(5)).exists())

    def test_unavailable_jellyfin_does_not_restore(self):
        self.run_job()
        self.resume = [1]
        self.fail_sessions = True
        with self.assertRaisesRegex(JellycacheError, "HTTP 503"):
            self.run_job()
        self.fail_sessions = False
        self.fail_episodes = True
        with self.assertRaisesRegex(JellycacheError, "HTTP 503"):
            self.run_job()
        self.assertTrue((self.storage.pool / self.rel(0)).exists())

    def test_changed_copy_is_never_discarded(self):
        self.run_job()
        source, backup, cache = self.storage.paths(self.rel(0), "disk1")
        cache.write_bytes(b"changed video")
        self.resume = [1]
        self.assertEqual(self.run_job().errors, 1)
        self.assertEqual(cache.read_bytes(), b"changed video")
        self.assertTrue(backup.exists())
        self.assertFalse(source.exists())

    def test_recovers_when_interrupted_after_array_rename(self):
        _, backup, cache = self.storage.paths(self.rel(0), "disk1")
        actual = files.rename_new

        def interrupt(src, dst):
            actual(src, dst)
            if dst == backup:
                raise KeyboardInterrupt

        with patch.object(files, "rename_new", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_job()
        self.assertTrue(backup.exists())
        self.assertTrue(cache.exists())
        self.assertEqual(files.Journal(self.settings).entries[self.rel(0)]["phase"], "caching")
        self.assertEqual(self.run_job().errors, 0)
        self.assertEqual(files.Journal(self.settings).entries[self.rel(0)]["phase"], "cached")

    def test_recovers_when_interrupted_after_restoring_the_array_name(self):
        self.run_job()
        self.resume = [1]
        source, backup, cache = self.storage.paths(self.rel(0), "disk1")
        actual = files.rename_new

        def interrupt(src, dst):
            actual(src, dst)
            if src == backup:
                raise KeyboardInterrupt

        with patch.object(files, "rename_new", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_job()
        self.assertTrue(source.exists())
        self.assertTrue(cache.exists())
        self.assertEqual(files.Journal(self.settings).entries[self.rel(0)]["phase"], "restoring")
        self.assertEqual(self.run_job().errors, 0)
        self.assertTrue(source.exists())
        self.assertFalse(cache.exists())
        self.assertNotIn(self.rel(0), files.Journal(self.settings).entries)

    def test_same_size_corruption_with_original_mtime_keeps_both_files(self):
        self.run_job()
        source, backup, cache = self.storage.paths(self.rel(0), "disk1")
        original = cache.read_bytes()
        stamp = backup.stat()
        backup.write_bytes(b"X" * len(original))
        os.utime(backup, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.resume = [1]
        self.assertEqual(self.run_job().errors, 1)
        self.assertEqual(cache.read_bytes(), original)
        self.assertEqual(source.read_bytes(), b"X" * len(original))
        self.assertIn(self.rel(0), files.Journal(self.settings).entries)

    def test_interrupted_after_hiding_cache_copy_resumes_verification(self):
        self.run_job()
        self.resume = []
        source, _, cache = self.storage.paths(self.rel(0), "disk1")
        expected = cache.read_bytes()
        actual = files.rename_new
        def interrupt(src, dst):
            actual(src, dst)
            if src == cache:
                raise KeyboardInterrupt
        with patch.object(files, "rename_new", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.run_job()
        self.assertEqual(source.read_bytes(), expected)
        self.assertEqual(self.run_job().errors, 0)
        self.assertEqual(source.read_bytes(), expected)
        self.assertFalse(files.Journal(self.settings).entries)

    def test_missing_pool_file_recovered_from_recorded_digest(self):
        self.run_job()
        source, _, cache = self.storage.paths(self.rel(0), "disk1")
        expected = cache.read_bytes()
        cache.unlink()
        self.resume = []
        self.assertEqual(self.run_job().errors, 0)
        self.assertEqual(source.read_bytes(), expected)

    def test_journal_failure_stops_before_touching_media(self):
        with patch.object(files, "atomic_write", side_effect=OSError("disk full")):
            with self.assertRaises(files.JournalWriteError):
                self.run_job()
        self.assertFalse(list(self.storage.pool.rglob("*")))
        self.assertFalse(list(self.storage.disks["disk1"].rglob("*.jellycache")))

    def test_recovers_an_interrupted_partial_copy(self):
        source, _, _ = self.storage.paths(self.rel(0), "disk1")
        expected = source.read_bytes()
        def interrupt(src, stage, target, signature):
            target.write(b"partial")
            raise KeyboardInterrupt
        with patch.object(files, "copy_verified", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.run_job()
        self.assertEqual(source.read_bytes(), expected)
        self.assertEqual(self.run_job().errors, 0)
        self.resume = []
        self.assertEqual(self.run_job().errors, 0)
        self.assertEqual(source.read_bytes(), expected)

    def test_legacy_disk_journal_resolves_through_array_view_using_digest(self):
        self.run_job()
        rel = self.rel(0)
        source, backup, cache = self.storage.paths(rel, "user0")
        original = cache.read_bytes()
        journal = files.Journal(self.settings)
        journal.entries[rel]["disk"] = "disk1"
        journal.save()
        # A remounted FUSE view may assign a different inode for the same file.
        stamp = backup.stat()
        replacement = backup.with_name("replacement")
        replacement.write_bytes(original)
        os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        os.replace(replacement, backup)
        self.resume = []
        self.assertEqual(self.run_job().errors, 0)
        self.assertEqual(source.read_bytes(), original)
        self.assertFalse(cache.exists())
        self.assertFalse(files.Journal(self.settings).entries)

    def test_changed_array_inode_with_different_content_is_held(self):
        self.run_job()
        rel = self.rel(0)
        source, backup, cache = self.storage.paths(rel, "user0")
        original = cache.read_bytes()
        stamp = backup.stat()
        replacement = backup.with_name("replacement")
        replacement.write_bytes(b"X" * len(original))
        os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        os.replace(replacement, backup)
        self.resume = []
        self.assertEqual(self.run_job().errors, 1)
        self.assertFalse(source.exists())
        self.assertEqual(cache.read_bytes(), original)
        self.assertEqual(backup.read_bytes(), b"X" * len(original))

    def test_rename_inode_changes_do_not_break_cache_restore(self):
        rel = self.rel(0)
        source, backup, cache = self.storage.paths(rel, "user0")
        original = source.read_bytes()
        rename = files.rename_new
        def fuse_rename(src, dst):
            rename(src, dst)
            if dst in (source, backup):
                stamp = dst.stat()
                replacement = dst.with_name("fuse-replacement")
                replacement.write_bytes(dst.read_bytes())
                os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                os.replace(replacement, dst)
        with patch.object(files, "rename_new", side_effect=fuse_rename):
            self.assertEqual(self.run_job().errors, 0)
            self.assertEqual(backup.read_bytes(), original)
            self.assertEqual(files.Journal(self.settings).entries[rel]["disk"], "user0")
            self.resume = []
            self.assertEqual(self.run_job().errors, 0)
        self.assertEqual(source.read_bytes(), original)
        self.assertFalse(backup.exists())
        self.assertFalse(cache.exists())

    def test_existing_array_file_is_not_overwritten(self):
        self.run_job()
        source, backup, cache = self.storage.paths(self.rel(0), "disk1")
        source.write_bytes(b"new version")
        self.resume = [1]
        self.assertEqual(self.run_job().errors, 1)
        self.assertEqual(source.read_bytes(), b"new version")
        self.assertTrue(backup.exists())
        self.assertTrue(cache.exists())

    def test_storage_rejects_traversal_and_symlink(self):
        with self.assertRaises(JellycacheError):
            self.api.media_path("/data/media/../Episode.mkv")
        (self.storage.pool / "TV").symlink_to(self.base)
        self.assertEqual(self.run_job().errors, 5)
        self.assertFalse(list(self.base.glob("A/**/*")))

    def test_rename_cannot_replace_existing_destination(self):
        src, dst = self.base / "src", self.base / "dst"
        src.write_text("source")
        dst.write_text("destination")
        with self.assertRaises(FileExistsError):
            files.rename_new(src, dst)
        self.assertEqual(src.read_text(), "source")
        self.assertEqual(dst.read_text(), "destination")

    def test_link_fallback_cannot_replace_existing_destination(self):
        src, dst = self.base / "src", self.base / "dst"
        src.write_bytes(b"source")
        dst.write_bytes(b"foreign file")
        with patch.object(files, "_rename_exclusive", side_effect=OSError(errno.EINVAL, "shfs")):
            with self.assertRaises(FileExistsError):
                files.rename_new(src, dst)
        self.assertEqual(src.read_bytes(), b"source")
        self.assertEqual(dst.read_bytes(), b"foreign file")

    def test_unsupported_link_fallback_preserves_source(self):
        src, dst = self.base / "src", self.base / "dst"
        src.write_bytes(b"source")
        with patch.object(files, "_rename_exclusive", side_effect=OSError(errno.EINVAL, "shfs")), \
                patch.object(files.os, "link", side_effect=OSError(errno.EPERM, "no links")):
            with self.assertRaises(OSError):
                files.rename_new(src, dst)
        self.assertEqual(src.read_bytes(), b"source")
        self.assertFalse(dst.exists())

    def interrupt_link(self, operation):
        source, backup, cache = self.storage.paths(self.rel(0), "user0")
        if operation in ("restore", "hide"):
            self.assertEqual(self.run_job().errors, 0)
            self.resume = []
        actual = os.link
        def interrupt(src, dst, **kwargs):
            actual(src, dst, **kwargs)
            if ((operation == "publish" and dst == cache)
                    or (operation == "archive" and dst == backup)
                    or (operation == "restore" and src == backup)
                    or (operation == "hide" and src == cache)):
                self.linked_paths = src, dst
                raise KeyboardInterrupt
        with patch.object(files.os, "link", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.run_job()
        self.assertTrue(os.path.samefile(*self.linked_paths))
        return source, backup, cache

    def recover_link(self, operation):
        with patch.object(files, "_rename_exclusive", side_effect=OSError(errno.EINVAL, "shfs")):
            source, backup, cache = self.interrupt_link(operation)
            self.assertEqual(self.run_job().errors, 0)
            self.resume = []
            self.assertEqual(self.run_job().errors, 0)
        self.assertEqual(source.read_bytes(), b"video 0")
        self.assertEqual(source.stat().st_nlink, 1)
        self.assertFalse(backup.exists())
        self.assertFalse(cache.exists())
        self.assertFalse(files.Journal(self.settings).entries)
        self.assertFalse(list(self.storage.pool.rglob("*.partial")))

    def test_link_fallback_recovers_interrupted_pool_publish(self):
        self.recover_link("publish")

    def test_link_fallback_recovers_interrupted_array_archive(self):
        self.recover_link("archive")

    def test_link_fallback_recovers_interrupted_array_restore(self):
        self.recover_link("restore")

    def test_link_fallback_recovers_interrupted_pool_hide(self):
        self.recover_link("hide")

    def test_interrupted_archive_with_missing_pool_keeps_playable_original(self):
        with patch.object(files, "_rename_exclusive", side_effect=OSError(errno.EINVAL, "shfs")):
            source, backup, cache = self.interrupt_link("archive")
            cache.unlink()
            self.assertEqual(self.run_job().errors, 1)
        self.assertEqual(source.read_bytes(), b"video 0")
        self.assertEqual(backup.read_bytes(), b"video 0")
        self.assertIn(self.rel(0), files.Journal(self.settings).entries)


if __name__ == "__main__":
    unittest.main()
