import json
import os
import re
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from core.config import JellycacheError, Settings
from core.file_operations import Journal, check_writable_mounts, mover_idle
from web.main import create_app
from web.services.scheduler_service import Service


@pytest.fixture
def config(tmp_path):
    data = json.loads((Path(__file__).parents[1] / "docs/config.example.json").read_text())
    data["state_dir"] = str(tmp_path / "state")
    return data


def test_dashboard_setup_and_worker_failure(tmp_path, monkeypatch, config):
    monkeypatch.setenv("JELLYCACHE_PASSWORD", "testing")
    monkeypatch.setenv("JELLYFIN_API_KEY", "fixture-key")
    app = create_app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/api/health").json() == {"status": "ok"}
        assert client.get("/").status_code == 401
        client.auth = ("admin", "testing")
        home = client.get("/settings")
        assert home.status_code == 200
        token = re.search(r'name="token" value="([^"]+)"', home.text)[1]
        assert client.post("/settings", data={**config, "token": "wrong"}).status_code == 403
        assert client.post("/settings", data={**config, "token": token}).status_code == 200
        assert "Scheduled preview" in client.get("/status").text
        assert client.post("/run/preview", data={"token": token}, follow_redirects=False).status_code == 303
        app.state.service.thread.join(10)
        state = app.state.service.snapshot()
        assert state["last"]["action"] == "preview"
        assert state["last"]["code"] == 1
        assert "not mounted" in "\n".join(state["lines"])
        assert "fixture-key" not in (tmp_path / "last-run.json").read_text()
        assert not (tmp_path / "state").exists()


def test_scheduler_uses_saved_mode_and_serializes_runs(tmp_path, config):
    service = Service(tmp_path)
    service.save(config)
    entered, finish = Event(), Event()

    def hold(mode):
        entered.set()
        finish.wait(3)
        with service.lock:
            service.mode = None

    with patch.object(service, "_execute", side_effect=hold) as execute:
        service.scheduled()
        assert entered.wait(1)
        assert not service.run("apply")
        with pytest.raises(ValueError, match="current run"):
            service.save(config)
        finish.set()
        service.thread.join(2)
        execute.assert_called_once_with("preview")
        service.save({**config, "scheduled_apply": True})
        service.scheduled()
        service.thread.join(2)
        assert execute.call_args.args == ("apply",)


def test_empty_journal_allows_reconfiguration(tmp_path, config):
    settings = Settings.from_dict(config)
    settings.state_dir.mkdir()
    Journal(settings).save()
    service = Service(tmp_path)
    service.save(config)
    service.save({**config, "jellyfin_user_id": "f" * 32})
    assert not Journal(Settings.load(service.config)).entries


def test_host_mover_and_readonly_disk_block_writes(tmp_path, monkeypatch):
    (tmp_path / "123").mkdir()
    (tmp_path / "123/cmdline").write_bytes(b"/bin/bash\0/usr/local/sbin/mover\0")
    monkeypatch.setenv("JELLYCACHE_HOST_PROC", str(tmp_path))
    with pytest.raises(JellycacheError, match="Mover is active"):
        mover_idle()
    with patch("os.statvfs") as stats:
        stats.return_value.f_flag = os.ST_RDONLY
        with pytest.raises(JellycacheError, match="read-only"):
            check_writable_mounts([Path("/mnt/disk2")])


def test_trial_blocks_all_write_entry_points_and_protects_views(tmp_path, monkeypatch, config):
    from core.app import main
    monkeypatch.setenv("JELLYCACHE_WRITE_MODE", "preview")
    monkeypatch.setenv("JELLYCACHE_PASSWORD", "testing")
    app = create_app(tmp_path)
    with TestClient(app) as client:
        for path in ("/", "/logs", "/cache", "/settings", "/status"):
            assert client.get(path).status_code == 401
        client.auth = ("admin", "testing")
        home = client.get("/settings")
        token = re.search(r'name="token" value="([^"]+)"', home.text)[1]
        assert home.headers["Cache-Control"] == "no-store"
        assert "frame-ancestors 'none'" in home.headers["Content-Security-Policy"]
        assert client.post("/settings", data={**config, "token": token}).status_code == 200
        assert client.post("/settings", data={**config, "scheduled_apply": "true", "token": token}).status_code == 400
        for action in ("apply", "restore"):
            assert client.post(f"/run/{action}", data={"token": token}).status_code == 400
        assert main(["--apply", "--config", str(tmp_path / "config.json")]) == 1
        assert not (tmp_path / "state").exists()


def test_repeated_failures_are_visible_without_exposing_media_names(tmp_path, monkeypatch):
    monkeypatch.setenv("JELLYCACHE_PASSWORD", "testing")
    app = create_app(tmp_path)
    service = app.state.service
    with TestClient(app) as client:
        service.messages.append("/private/media/title.mkv")
        service.record_result("apply", 1)
        assert client.get("/api/health").status_code == 200
        service.record_result("apply", 1)
        response = client.get("/api/health")
        assert response.status_code == 503
        assert "title.mkv" not in response.text
        assert Service(tmp_path).last_report()["failures"] == 2
        service.record_result("apply", 0)
        assert client.get("/api/health").status_code == 200
