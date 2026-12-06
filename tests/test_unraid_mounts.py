import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.config import JellycacheError
from core.unraid_install import unraid_template
from core.unraid_mounts import INVENTORY, array_mounts, validate_array_bindings

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "templates/jellycache-d.xml"


def mountinfo(*names):
    return "".join(f"{i} 1 8:{i} / /mnt/{name} rw - xfs /dev/md{i} rw\n"
                   for i, name in enumerate(names, 1))


def test_compose_uses_only_mounted_numbered_disks_in_numeric_order():
    info = mountinfo("disk10", "disk1/media", "disks", "disk3", "user0", "cache", "disk0", "disk01")
    output = subprocess.run([sys.executable, "-m", "core.unraid_install", "compose"],
                            cwd=ROOT, input=info, text=True, capture_output=True, check=True)
    service = json.loads(output.stdout)["services"]["jellycache"]
    assert service["environment"][INVENTORY] == "disk3,disk10"
    assert service["environment"]["JELLYCACHE_WRITE_MODE"] == "preview"
    assert all(v["read_only"] for v in service["volumes"])
    assert service["volumes"][:-1] == [
        {"type": "bind", "source": p, "target": p, "read_only": True, "bind": {"create_host_path": False}}
        for p in ("/mnt/disk3", "/mnt/disk10")
    ]


def test_stopped_array_produces_no_override():
    output = subprocess.run([sys.executable, "-m", "core.unraid_install", "compose"],
                            cwd=ROOT, input=mountinfo("cache"), text=True, capture_output=True)
    assert output.returncode and not output.stdout
    assert "Start the array" in output.stderr


def test_template_refresh_preserves_gui_settings(tmp_path):
    disks = array_mounts(mountinfo("disk1", "disk4").splitlines())
    root = ET.fromstring(unraid_template(disks, TEMPLATE))
    root.find("./Config[@Target='JELLYFIN_API_KEY']").text = "fixture-secret"
    root.find("./Config[@Target='/mnt/cache']").set("Target", "/mnt/fast")
    user = tmp_path / "my-jellycache-d.xml"
    ET.ElementTree(root).write(user, encoding="utf-8")
    new_disks = array_mounts(mountinfo("disk2", "disk4").splitlines())
    rendered = unraid_template(new_disks, user)
    user.write_text(rendered)
    assert unraid_template(new_disks, user) == rendered
    refreshed = ET.fromstring(rendered)
    assert refreshed.findtext("./Config[@Target='JELLYFIN_API_KEY']") == "fixture-secret"
    assert refreshed.find("./Config[@Target='/mnt/fast']") is not None
    assert refreshed.find("./Config[@Target='/mnt/disk1']") is None
    assert refreshed.findtext(f"./Config[@Target='{INVENTORY}']") == "disk2,disk4"
    for disk in new_disks:
        node = refreshed.find(f"./Config[@Target='{disk}']")
        assert node.text == str(disk) and node.get("Mode") == "ro"


def test_new_disk_detected_even_when_container_cannot_see_it(tmp_path):
    (tmp_path / "1").mkdir()
    (tmp_path / "1/mountinfo").write_text(mountinfo("disk1", "disk3"))
    with pytest.raises(JellycacheError, match=r"New array disks.*?/mnt/disk3.*?install-unraid.sh"):
        validate_array_bindings([Path("/mnt/disk1")], tmp_path, "disk1")
    (tmp_path / "1/mountinfo").write_text(mountinfo("disk3"))
    with pytest.raises(JellycacheError, match=r"no longer mounted: /mnt/disk1"):
        validate_array_bindings([Path("/mnt/disk1"), Path("/mnt/disk3")], tmp_path, "disk1,disk3")


def test_restricted_host_proc_uses_propagated_mounts():
    with patch.object(Path, "open", side_effect=PermissionError):
        validate_array_bindings([Path("/mnt/disk2")], Path("/host/proc"), "disk2")
        with pytest.raises(JellycacheError, match="New array disks.*disk3"):
            validate_array_bindings([Path("/mnt/disk2"), Path("/mnt/disk3")], Path("/host/proc"), "disk2")


def test_matching_inventory_uses_host_device_identity(tmp_path):
    (tmp_path / "1").mkdir()
    (tmp_path / "1/mountinfo").write_text(mountinfo("disk3"))
    visible = [Path("/mnt/disk3")]
    with patch.object(Path, "stat", return_value=SimpleNamespace(st_dev=os.makedev(8, 1))):
        validate_array_bindings(visible, tmp_path, "disk3")
    with patch.object(Path, "stat", return_value=SimpleNamespace(st_dev=os.makedev(8, 2))):
        with pytest.raises(JellycacheError, match="differ at /mnt/disk3"):
            validate_array_bindings(visible, tmp_path, "disk3")
