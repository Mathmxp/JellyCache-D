"""Empty-folder cleanup after restoring managed cache files."""

import pytest

from core.system_utils import cleanup_empty_parent_folders


@pytest.fixture
def cache_root(tmp_path):
    root = tmp_path / "cache"
    root.mkdir()
    return root


class TestCleanupEmptyParentFolders:
    """Walk up from a removed file, stopping at the boundary or a non-empty dir."""

    def test_removes_single_empty_folder(self, cache_root):
        movie_dir = cache_root / "Movies" / "Sonic the Hedgehog 3 (2024)"
        movie_dir.mkdir(parents=True)
        film = movie_dir / "Sonic.mkv"
        film.write_text("x")
        film.unlink()

        removed = cleanup_empty_parent_folders(str(film), str(cache_root))

        assert removed == 2  # the movie folder and the now-empty Movies folder
        assert not movie_dir.exists()
        assert cache_root.exists()

    def test_climbs_multiple_empty_levels(self, cache_root):
        season = cache_root / "TV Shows" / "Slow Horses" / "Season 01"
        season.mkdir(parents=True)
        ep = season / "S01E01.mkv"
        ep.write_text("x")
        ep.unlink()

        removed = cleanup_empty_parent_folders(str(ep), str(cache_root))

        assert removed == 3
        assert not (cache_root / "TV Shows").exists()

    def test_stops_at_non_empty_folder(self, cache_root):
        season = cache_root / "TV Shows" / "Slow Horses" / "Season 01"
        season.mkdir(parents=True)
        gone = season / "S01E01.mkv"
        gone.write_text("x")
        keep = season / "S01E02.mkv"
        keep.write_text("x")
        gone.unlink()

        removed = cleanup_empty_parent_folders(str(gone), str(cache_root))

        assert removed == 0
        assert season.exists()
        assert keep.exists()

    def test_stops_partway_up_when_sibling_remains(self, cache_root):
        show = cache_root / "TV Shows" / "Slow Horses"
        season1 = show / "Season 01"
        season2 = show / "Season 02"
        season1.mkdir(parents=True)
        season2.mkdir(parents=True)
        (season2 / "S02E01.mkv").write_text("x")
        ep = season1 / "S01E01.mkv"
        ep.write_text("x")
        ep.unlink()

        removed = cleanup_empty_parent_folders(str(ep), str(cache_root))

        assert removed == 1  # Season 01 only — the show folder still has Season 02
        assert not season1.exists()
        assert show.exists()

    def test_never_removes_the_boundary_itself(self, cache_root):
        orphan = cache_root / "Movie.mkv"
        orphan.write_text("x")
        orphan.unlink()

        removed = cleanup_empty_parent_folders(str(orphan), str(cache_root))

        assert removed == 0
        assert cache_root.exists()

    def test_file_outside_boundary_is_a_noop(self, tmp_path):
        outside = tmp_path / "elsewhere" / "Movies" / "Film"
        outside.mkdir(parents=True)
        f = outside / "Film.mkv"
        f.write_text("x")
        f.unlink()

        removed = cleanup_empty_parent_folders(str(f), str(tmp_path / "cache"))

        assert removed == 0
        assert outside.exists()

    def test_sibling_prefix_is_not_treated_as_inside(self, tmp_path):
        """/mnt/cache_downloads must not count as living inside /mnt/cache."""
        boundary = tmp_path / "cache"
        boundary.mkdir()
        lookalike = tmp_path / "cache_downloads" / "Movies"
        lookalike.mkdir(parents=True)
        f = lookalike / "Film.mkv"
        f.write_text("x")
        f.unlink()

        removed = cleanup_empty_parent_folders(str(f), str(boundary))

        assert removed == 0
        assert lookalike.exists()

    def test_missing_arguments_are_safe(self):
        assert cleanup_empty_parent_folders("", "/mnt/cache") == 0
        assert cleanup_empty_parent_folders("/mnt/cache/x.mkv", "") == 0
