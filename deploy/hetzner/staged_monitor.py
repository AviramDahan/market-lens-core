"""A private monitor workspace. Only the host holding writer.lock publishes outputs."""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from app import monitor_outbox

from .host_archive import sha256, validate_outbox, validate_workbook_parser
from .staged_scanner import CONTAINER_HISTORY, promote_files


class MonitorStage:
    """Use the scanner's Compose override, without copying histories on every poll."""

    def __init__(self, root: Path, source: Path):
        self.root = root
        self.tracker = root / "agent_tracker"
        self.results = root / "agent_results"
        self.runtime = root / "runtime"
        self.book = self.tracker / source.name
        self.heartbeat = self.runtime / "monitor/latest_status.json"
        self.outbox = self.runtime / "outbox/monitor.json"
        for directory in (self.tracker, self.results / "position_monitor", self.results / "diagnostics",
                          self.heartbeat.parent, self.outbox.parent):
            directory.mkdir(parents=True)
        # Postprocessing reads existing scanner evidence through the read-only
        # history mount. Dashboard, diagnostics and monitor outputs are private.
        for name in ("screenshots", "summaries", "decisions", "runtime", "audits", "charts"):
            (self.results / name).symlink_to(CONTAINER_HISTORY / name, target_is_directory=True)
        shutil.copyfile(source, self.book)

    def _file(self, path: Path) -> Path:
        if (not path.is_file() or path.stat().st_nlink != 1
                or path.resolve() != self.root.resolve() / path.relative_to(self.root)):
            raise RuntimeError(f"Missing or unsafe monitor output: {path.name}")
        return path

    def _json(self, path: Path) -> dict:
        value = json.loads(self._file(path).read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise RuntimeError("Invalid monitor output")
        return value

    def read_result(self, before: str) -> tuple[dict, bool]:
        status, changed, _ = self._validated_result(before)
        return status, changed

    def _validated_result(self, before: str) -> tuple[dict, bool, dict | None]:
        status = self._json(self.heartbeat)
        count = status.get("event_count")
        if (status.get("schema_version") != 1
                or status.get("status") not in {"MONITOR_OK", "MONITOR_DEGRADED"}
                or not isinstance(status.get("run_id"), str)
                or not re.fullmatch(r"monitor_[0-9]{8}_[0-9]{6}", status["run_id"])
                or not isinstance(status.get("timestamp"), str) or not status["timestamp"]
                or type(count) is not int or count < 0):
            raise RuntimeError("Invalid staged monitor heartbeat")
        after = sha256(self._file(self.book))
        changed = after != before
        payload = None
        if count:
            if not changed:
                raise RuntimeError("Monitor event without a changed portfolio")
            payload = self._json(self.outbox)
            validate_outbox("monitor.json", payload)
            if (payload.get("delivery_state") != "READY" or "attempt_id" in payload
                    or payload.get("tracker_before") != before or payload.get("tracker_after") != after
                    or payload.get("run_id") != status["run_id"].removeprefix("monitor_")
                    or payload.get("timestamp") != status["timestamp"]
                    or len(payload["events"]) != count):
                raise RuntimeError("Staged outbox differs from monitor heartbeat")
        elif self.outbox.exists() or self.outbox.is_symlink():
            raise RuntimeError("Unexpected staged monitor outbox")
        return status, changed, payload

    def publish(self, repo: Path, state: Path, tracker: Path, before: str,
                result: tuple[dict, bool]) -> None:
        """Only call after the private workers have returned successfully under writer.lock."""
        status, changed, payload = self._validated_result(before)
        if (status, changed) != result:
            raise RuntimeError("Staged monitor outcome changed during postprocessing")
        outbox = state / "outbox/monitor.json"
        targets = []
        if changed:
            run_id = status["run_id"]
            dashboard = self.results / "dashboard_snapshot.json"
            diagnostics = self.results / "diagnostics" / f"diagnostics_{run_id}.json"
            summary = self.results / "position_monitor" / f"position_{run_id}.md"
            snapshot = self._json(dashboard)
            if (snapshot.get("status") != "ok"
                    or snapshot.get("latest_run", {}).get("run_id") != run_id
                    or self._json(diagnostics).get("run_id") != run_id):
                raise RuntimeError("Staged monitor dashboard identity mismatch")
            validate_workbook_parser(self.book)
            targets.append((self.book, tracker))
            for source in (summary, diagnostics, dashboard):
                targets.append((self._file(source), repo / "agent_results" / source.relative_to(self.results)))
        targets.append((self.heartbeat, state / "monitor/latest_status.json"))
        destinations = [target for _, target in targets]
        if payload is not None:
            destinations.append(outbox)
        for target in destinations:
            if target.is_symlink() or target.resolve() != target.absolute():
                raise RuntimeError("Unsafe monitor destination")
        if (list((state / "outbox").glob("*.json")) or sha256(tracker) != before):
            raise RuntimeError("Monitor baseline changed before promotion")
        # A stage can disappear at any time. Keep a non-sendable reservation
        # outside it through promotion, even if ordinary rollback succeeds.
        if payload is not None:
            monitor_outbox.create(outbox, payload, tracker=tracker, candidate=self.book)
        promote_files(self.root, targets)
        if payload is not None:
            monitor_outbox.release_saved(outbox, tracker)
