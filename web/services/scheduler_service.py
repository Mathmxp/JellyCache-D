"""Schedule cache runs and serialize them with dashboard actions."""

import json
import subprocess
import sys
import threading
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler

from core.config import Settings, media_writes_enabled
from core.file_operations import Journal, atomic_write

ROOT = Path(__file__).resolve().parents[2]
INTERVAL_MINUTES = 15


class Service:
    def __init__(self, directory):
        self.directory = directory
        self.config = directory / "config.json"
        self.report = directory / "last-run.json"
        self.lock = threading.Lock()
        self.thread = None
        self.mode = None
        self.messages = deque(maxlen=200)
        self.scheduler = BackgroundScheduler(
            job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 60}
        )

    def start(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.scheduler.add_job(self.scheduled, "interval", minutes=INTERVAL_MINUTES, id="continue-watching")
        self.scheduler.start()

    def stop(self):
        self.scheduler.shutdown(wait=True)
        with self.lock:
            thread = self.thread
        if thread:
            thread.join()

    def settings(self):
        if not self.config.exists():
            return {}
        return json.loads(self.config.read_text())

    def save(self, data):
        settings = Settings.from_dict(data)
        with self.lock:
            if self.mode:
                raise ValueError("Wait for the current run to finish before changing settings")
            if data.get("scheduled_apply") and not media_writes_enabled():
                raise ValueError("This installation has read-only media access")
            previous = self.settings()
            if previous:
                journal = Journal(Settings.from_dict(previous))
                if journal.entries and (settings.identity != journal.settings.identity
                                        or data["state_dir"] != str(journal.settings.state_dir)):
                    raise ValueError("Restore managed episodes before changing the server, user or media paths")
            atomic_write(self.config, json.dumps(data, indent=2) + "\n")

    def scheduled(self):
        if self.config.is_file():
            self.run("scheduled")

    def run(self, action):
        with self.lock:
            if self.mode is not None:
                return False
            config = self.settings()
            Settings.from_dict(config)
            if action == "scheduled":
                action = "apply" if config.get("scheduled_apply") is True and media_writes_enabled() else "preview"
            if action in {"apply", "restore"} and not media_writes_enabled():
                raise ValueError("This installation has read-only media access")
            if action not in {"preview", "apply", "restore"}:
                raise ValueError("Unknown cache operation")
            self.mode = action
            self.messages.clear()
            self.thread = threading.Thread(target=self._execute, args=(action,), name="cache-run")
            self.thread.start()
            return True

    def _execute(self, action):
        command = [sys.executable, "-u", str(ROOT / "jellycache.py"), "--config", str(self.config)]
        if action in {"apply", "restore"}:
            command.append("--apply")
        if action == "restore":
            command.append("--restore-all")
        code = 1
        try:
            with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, errors="replace") as process:
                for line in process.stdout:
                    message = line.rstrip()
                    with self.lock:
                        self.messages.append(message)
                code = process.wait()
        except OSError as exc:
            with self.lock:
                self.messages.append(str(exc))
        finally:
            with self.lock:
                try:
                    self.record_result(action, code)
                finally:
                    self.mode = None

    def last_report(self):
        try:
            record = json.loads(self.report.read_text())
            if not isinstance(record, dict) or type(record.get("failures", 0)) is not int:
                raise ValueError("Invalid run report")
            return record
        except FileNotFoundError:
            return {}
        except (ValueError, UnicodeError):
            return {"failures": 2, "code": 1, "action": "run",
                    "lines": ["Previous run report unreadable. The next run will replace it."]}

    def record_result(self, action, code):
        # Survives container restarts. One transient failure gets a scheduled retry.
        failures = self.last_report().get("failures", 0) + 1 if code else 0
        record = {"action": action, "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  "code": code, "lines": list(self.messages), "failures": failures}
        atomic_write(self.report, json.dumps(record) + "\n")

    def snapshot(self):
        with self.lock:
            last = self.last_report()
            return {"mode": self.mode, "last": last,
                    "lines": list(self.messages) if self.mode else last.get("lines", [])}
