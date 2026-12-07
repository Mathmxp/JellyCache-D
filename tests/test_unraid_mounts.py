import os
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.config import JellycacheError, Settings
from core.file_operations import Storage

ROOT = Path(__file__).resolve().parents[1]


def settings():
    return Settings.from_dict({
        "jellyfin_url": "http://tower:8096", "jellyfin_user_id": "1" * 32,
        "jellyfin_media_root": "/data/media", "share_root": "/mnt/user/data/media",
        "pool_root": "/mnt/cache/data/media", "state_dir": "/config/state",
    })


def mount_device(path):
    devices = {"/mnt/user": 1, "/mnt/user0": 2, "/mnt/cache": 3}
    return SimpleNamespace(st_dev=devices[str(path)])


def storage_with_mounts(mounts, readonly=0):
    with (patch.object(Path, "is_mount", new=lambda path: str(path) in mounts),
          patch.object(Path, "is_symlink", return_value=False),
          patch.object(Path, "is_dir", return_value=True),
          patch.object(Path, "resolve", new=lambda path: path),
          patch.object(Path, "stat", new=mount_device),
          patch("os.statvfs", return_value=SimpleNamespace(f_flag=readonly))):
        return Storage(settings())


def test_array_paths_match_original_project_without_disk_bindings(monkeypatch):
    monkeypatch.setenv("JELLYCACHE_WRITE_MODE", "apply")
    storage = storage_with_mounts({"/mnt/user", "/mnt/user0", "/mnt/cache"})
    relative = Path("TV/Show/Episode.mkv")
    source, backup, cache = storage.paths(relative, "user0")
    assert str(source) == "/mnt/user0/data/media/TV/Show/Episode.mkv"
    assert str(backup) == str(source) + ".jellycache"
    assert str(cache) == "/mnt/cache/data/media/TV/Show/Episode.mkv"
    assert storage.paths(relative, "disk4") == (source, backup, cache)


@pytest.mark.parametrize("missing", ["/mnt/user", "/mnt/user0", "/mnt/cache"])
def test_missing_mount_stops_before_media_io(missing):
    with pytest.raises(JellycacheError, match="not mounted"):
        storage_with_mounts({"/mnt/user", "/mnt/user0", "/mnt/cache"} - {missing})


def test_readonly_mounts_support_preview_and_block_apply(monkeypatch):
    mounts = {"/mnt/user", "/mnt/user0", "/mnt/cache"}
    monkeypatch.setenv("JELLYCACHE_WRITE_MODE", "preview")
    storage_with_mounts(mounts, readonly=os.ST_RDONLY)
    monkeypatch.setenv("JELLYCACHE_WRITE_MODE", "apply")
    with pytest.raises(JellycacheError, match="Read/Write"):
        storage_with_mounts(mounts, readonly=os.ST_RDONLY)


def test_user_template_is_installable_without_generation():
    root = ET.parse(ROOT / "templates/jellycache-d.xml").getroot()
    assert root.findtext("Repository") == "ghcr.io/mathmxp/jellycache-d:latest"
    mounts = {node.get("Target"): (node.text, node.get("Mode"))
              for node in root.findall("Config") if node.get("Type") == "Path"}
    assert mounts["/mnt/user0"] == ("/mnt/user0", "rw")
    assert mounts["/mnt/cache"] == ("/mnt/cache", "rw")
    assert mounts["/mnt/user"] == ("/mnt/user", "ro")
    assert not any(name.startswith("/mnt/disk") for name in mounts)
    assert root.findtext("Privileged") == "false"


def test_unraid_form_can_render_all_configs_and_both_credentials():
    # Unraid's xmlToVar forwards only attributes present in the XML. Its
    # makeConfig then calls opts.Default.split for every Variable.
    root = ET.parse(ROOT / "templates/jellycache-d.xml").getroot()
    fields = {"Name", "Target", "Default", "Mode", "Description",
              "Type", "Display", "Required", "Mask"}
    configs = {node.get("Target"): node for node in root.findall("Config")}
    for node in configs.values():
        assert fields <= node.attrib.keys(), node.get("Name")
        if node.get("Type") == "Variable":
            assert isinstance(node.get("Default"), str)
    for target in ("JELLYFIN_API_KEY", "JELLYCACHE_PASSWORD"):
        field = configs[target]
        assert field.get("Display") == "always"
        assert field.get("Mask") == "true"
        assert field.get("Required") == "true"
        assert field.get("Default") == ""
        assert not field.text
