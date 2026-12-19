"""Linux parent-death regression with real locks and an offline archive store."""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
THIS_FILE = Path(__file__).resolve()
WAIT_SECONDS = 20
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux fork and flock")

if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))


class FakeStore:
    repository = "qa/fictional-checkpoint-processes"

    def __init__(self, root: Path, on_verified=None):
        self.root = root
        self.on_verified = on_verified

    def require_private(self):
        pass

    def release(self, tag, create=False):
        return tag.removeprefix("host-v1-")

    def put(self, release, name, path):
        destination = self.root / release / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        body = path.read_bytes()
        if destination.exists():
            assert destination.read_bytes() == body, "Fake immutable asset changed"
        else:
            destination.write_bytes(body)

    def get(self, generation, name, output, *, expected_sha=None, expected_bytes=None):
        body = (self.root / generation / name).read_bytes()
        if expected_sha is not None:
            assert hashlib.sha256(body).hexdigest() == expected_sha
        if expected_bytes is not None:
            assert len(body) == expected_bytes
        output.write_bytes(body)
        if name == "verified.json" and self.on_verified is not None:
            self.on_verified(generation)


def _deny_network(event, _args):
    if event.startswith("socket."):
        raise AssertionError("The checkpoint process regression must stay offline")


def _write_json(path: Path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    temporary.replace(path)


def _wait_for_file(path: Path, timeout=WAIT_SECONDS):
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for {path.name}")
        time.sleep(0.02)


def _wait_pid(pid: int, timeout=WAIT_SECONDS):
    deadline = time.monotonic() + timeout
    while True:
        finished, status = os.waitpid(pid, os.WNOHANG)
        if finished:
            return os.waitstatus_to_exitcode(status)
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for child {pid}")
        time.sleep(0.02)


def _assert_locked(path: Path):
    import fcntl

    with path.open("a") as probe:
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        fcntl.flock(probe, fcntl.LOCK_UN)
    raise AssertionError(f"Parent A did not hold {path.name}")


def _make_source(root: Path):
    from deploy.hetzner import archive_checkpoint as checkpoint
    from openpyxl import Workbook

    repo, state = root / "repo", root / "state"
    (repo / "agent_results").mkdir(parents=True)
    (repo / "agent_tracker").mkdir()
    (state / "outbox").mkdir(parents=True)
    (state / "deployed_revision").write_text("qa-fictional-revision", encoding="utf-8")
    (repo / "agent_results/dashboard_snapshot.json").write_text('{"status":"ok"}', encoding="utf-8")
    (repo / "agent_results/telegram_notifications.jsonl").write_text("", encoding="utf-8")
    workbook = Workbook()
    try:
        workbook.active.title = "Open Positions"
        workbook.active.append(["ticker", "quantity"])
        workbook.active.append(["QA_FIXTURE", 2])
        workbook.create_sheet("Trade Log").append(["ticker", "action"])
        workbook.save(repo / checkpoint.TRACKER.removeprefix("repo/"))
    finally:
        workbook.close()
    return repo, state


def _publisher_child(root: Path, arguments: list[str]):
    from deploy.hetzner import archive_checkpoint as checkpoint

    scratch = Path(arguments[arguments.index("--scratch") + 1])

    def pause_before_proof_return(generation):
        _write_json(root / "publisher-ready.json", {
            "pid": os.getpid(), "parent": os.getppid(),
            "generation": generation, "scratch": str(scratch),
        })
        _wait_for_file(root / "resume-publisher", timeout=60)

    store = FakeStore(root / "fake-archive", pause_before_proof_return)
    original = checkpoint.Checkpoints
    checkpoint.Checkpoints = lambda repo, state: original(repo, state, store=store)
    checkpoint.REPO, checkpoint.STATE = root / "repo", root / "state"
    sys.argv = [str(THIS_FILE), *arguments]
    return checkpoint.main()


def _parent_a(root: Path):
    from deploy.hetzner import archive_checkpoint as checkpoint
    from deploy.hetzner.github_archive import GitHubArchive

    class ChildTransportStore(FakeStore, GitHubArchive):
        """Select child publication without constructing a network client."""

    def offline_child(command, **kwargs):
        assert command[1:4] == ["-m", "deploy.hetzner.archive_checkpoint", "publish-frozen"]
        redirected = [sys.executable, str(THIS_FILE), "--publisher-child", str(root), *command[3:]]
        try:
            return subprocess.run(redirected, **kwargs)
        except subprocess.CalledProcessError as error:
            print(error.stderr, file=sys.stderr)
            raise

    # Only the transport is redirected; save, pending state, locks and cursor checks are real.
    checkpoint.subprocess = SimpleNamespace(run=offline_child,
        TimeoutExpired=subprocess.TimeoutExpired, CalledProcessError=subprocess.CalledProcessError)
    state = root / "state"
    with checkpoint.exclusive(state / "writer.lock"):
        _write_json(state / "outbox/scanner.json", {
            "schema_version": 1,
            "records": [{"ticker": "QA_FIXTURE", "message": "Never send this fixture",
                         "dedupe_key": "qa-process-alert"}],
        })
        checkpoints = checkpoint.Checkpoints(root / "repo", state,
                                             store=ChildTransportStore(root / "fake-archive"))
        checkpoints.save("qa-parent-a")


def _scenario(root: Path):
    from deploy.hetzner import archive_checkpoint as checkpoint

    # This dedicated supervisor adopts/reaps the orphan instead of relying on PID 1.
    libc = ctypes.CDLL(None, use_errno=True)
    assert libc.prctl(36, 1, 0, 0, 0) == 0, f"PR_SET_CHILD_SUBREAPER failed: {ctypes.get_errno()}"
    children = []
    try:
        checkpoint.require_headroom = lambda *_args: None
        repo, state = _make_source(root)
        checkpoints = checkpoint.Checkpoints(repo, state, store=FakeStore(root / "fake-archive"))
        cursor = checkpoints.root / "last_verified.json"
        tracker = repo / checkpoint.TRACKER.removeprefix("repo/")
        tracker_before = tracker.read_bytes()
        with checkpoint.exclusive(state / "writer.lock"):
            baseline = checkpoints.save("qa-baseline", bootstrap=True)

        parent = os.fork()
        if parent == 0:
            try:
                _parent_a(root)
            except BaseException:
                traceback.print_exc()
                os._exit(1)
            os._exit(0)
        children.append(parent)
        ready = root / "publisher-ready.json"
        _wait_for_file(ready)
        publisher = json.loads(ready.read_text(encoding="utf-8"))
        children.append(publisher["pid"])
        assert publisher["parent"] == parent
        assert publisher["generation"] != baseline["manifest"]["generation"]
        _assert_locked(state / "writer.lock")
        _assert_locked(checkpoints.root / "publisher.lock")
        assert json.loads(cursor.read_text())["manifest"] == baseline["manifest"]

        os.kill(parent, signal.SIGKILL)  # Kill only the lock owner, never its publisher.
        assert _wait_pid(parent) == -signal.SIGKILL
        children.remove(parent)
        os.kill(publisher["pid"], 0)
        assert not (Path(publisher["scratch"]) / "verified-result.json").exists()

        with checkpoint.exclusive(state / "writer.lock"):
            recovered = checkpoints.recover()
            assert recovered["manifest"]["generation"] == publisher["generation"]
            assert recovered["proof"]["delivery_state"] == "VERIFIED_PENDING_DELIVERY"
            # Simulate the existing consumer's receipt/unlink without calling Telegram.
            (repo / checkpoint.RECEIPTS.removeprefix("repo/")).write_text(
                '{"key":"qa-process-alert","sent_at":"2026-10-20T00:00:00Z"}\n', encoding="utf-8")
            (state / "outbox/scanner.json").unlink()
            authoritative = checkpoints.save("qa-authoritative-b")
        assert authoritative["manifest"]["generation"] != publisher["generation"]
        assert authoritative["proof"]["delivery_state"] == "COMPLETE"
        assert not (checkpoints.root / "pending.json").exists()
        cursor_before_resume = cursor.read_bytes()

        (root / "resume-publisher").touch()
        assert _wait_pid(publisher["pid"]) == 0
        children.remove(publisher["pid"])
        result = Path(publisher["scratch"]) / "verified-result.json"
        assert json.loads(result.read_text())["manifest"]["generation"] == publisher["generation"]
        assert cursor.read_bytes() == cursor_before_resume, "Orphan A rolled the authoritative cursor back"
        assert checkpoints.receipt()["manifest"] == authoritative["manifest"]
        assert not (state / "outbox/scanner.json").exists()
        assert tracker.read_bytes() == tracker_before
    finally:
        for pid in children:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for pid in children:
            try:
                _wait_pid(pid, timeout=5)
            except ChildProcessError:
                pass


def _competing_writers(root: Path):
    """Cooperating host writers; omit Docker, remote git, prices and notification delivery."""
    from openpyxl import load_workbook
    from app.workbook_retention import enforce_tracker_size, save_workbook_atomically
    from deploy.hetzner import archive_checkpoint as checkpoint, host_archive as archive
    from deploy.hetzner import local_write_fence as fence, run_runtime as runtime

    repo, state = _make_source(root)
    (state / "monitor").mkdir()
    tracker = repo / checkpoint.TRACKER.removeprefix("repo/")
    revision = (state / "deployed_revision").read_text()
    store = FakeStore(root / "fake-archive")
    backend = checkpoint.Checkpoints(repo, state, store=store)
    checkpoint.require_headroom = fence.require_headroom = runtime.require_headroom = lambda *_: None
    runtime.REPO, runtime.STATE, runtime.TRACKER = repo, state, tracker
    runtime.Checkpoints = lambda *_: backend
    runtime.archive_enabled = lambda: True
    runtime.output = lambda *_: revision

    def forbidden(*args, **kwargs):
        raise AssertionError("Unexpected command, alert or delivery")

    def preflight():
        _assert_locked(state / "writer.lock")
        fence.recover_local_write(backend, revision)
        backend.recover()

    runtime.require_live_preflight = preflight
    os.environ["MARKET_LENS_ISOLATE_MONITOR"] = "false"
    runtime.run = runtime.report_runtime_alert = runtime.deliver = forbidden
    with runtime.writer_lock():
        baseline = backend.save(revision, bootstrap=True)

    def scanner(command, *, timeout, stage):
        assert stage is not None
        if command[-1] == "deploy/hetzner/postprocess.py":
            return
        assert command[-1] == "agent/market_lens_ui_agent.py"
        assert (stage.tracker / tracker.name).read_bytes() == tracker.read_bytes()
        _write_json(stage.results / "runtime/market_lens_agent_stale.json",
                    {"run_status": "COMPLETE", "result_cards_read": 1})
        (root / "staged").touch()
        _wait_for_file(root / "attempt-promotion")

    def monitor(command, *, timeout):
        _assert_locked(state / "writer.lock")
        if command[-1] == "deploy/hetzner/postprocess.py":
            result = enforce_tracker_size(tracker, rewrite_bytes=1, max_rows=1)
            assert result["retention"]["rows_removed"] == 1
            return
        assert command[-1] == "agent/position_monitor.py"
        (root / "attempt-promotion").touch()
        deadline = time.monotonic() + WAIT_SECONDS
        waiter = state / "coordination/scanner_wait.json"
        while json.loads(waiter.read_text())["status"] != "WAITING_FOR_WRITER":
            assert time.monotonic() < deadline, "Scanner never contended for the real lock"
            time.sleep(0.02)
        book = load_workbook(tracker)
        try:
            assert book["Open Positions"]["B2"].value == 2
            book["Open Positions"]["B2"] = 1
            book["Trade Log"].append(["QA_FIXTURE", "TAKE_PARTIAL_PROFIT"])
            watch = book.create_sheet("Setup Watchlist")
            for value in ("header", "old", "new"):
                watch.append([value])
            save_workbook_atomically(book, tracker)
        finally:
            book.close()
        _write_json(state / "monitor/latest_status.json",
                    {"run_id": "qa", "status": "MONITOR_OK", "event_count": 1})
        _write_json(state / "outbox/monitor.json", {
            "schema_version": 1, "events": [{"position": {"quantity": 2}, "event": {
                "ticker": "QA_FIXTURE", "action": "TAKE_PARTIAL_PROFIT", "quantity": 1,
                "triggered_at": "2026-09-04T14:13:00Z", "trigger_price": 110,
                "high": 111, "low": 108, "close": 109, "cash_in": 110, "note": "qa",
            }}],
        })

    child = os.fork()
    if child == 0:
        try:
            runtime.worker = scanner
            sys.argv = ["run_runtime.py", "scanner"]
            with pytest.raises(runtime.ScannerSnapshotStale):
                runtime.main()
        except BaseException:
            traceback.print_exc()
            os._exit(1)
        os._exit(0)

    # Fault only the monitor process, after freezing and before verification.
    failed = {}

    def fail_upload(generation, name, path):
        _assert_locked(state / "writer.lock")
        pending = json.loads((backend.root / "pending.json").read_text())
        assert pending["generation"] == generation
        assert backend.receipt()["manifest"] == baseline["manifest"]
        failed.update(generation=generation, snapshot=tracker.read_bytes())
        raise OSError("offline publish interruption")

    store.put = fail_upload
    _wait_for_file(root / "staged")
    runtime.worker = monitor
    sys.argv = ["run_runtime.py", "monitor"]
    with pytest.raises(OSError, match="offline publish interruption"):
        runtime.main()
    assert _wait_pid(child) == 0
    # The queued scanner recovered the frozen generation, then rejected its
    # private pre-monitor snapshot. Retry must not rerun the event or re-freeze.
    assert not (backend.root / "pending.json").exists()
    assert not (backend.root / "local_write.json").exists()
    assert not (repo / "agent_results/runtime/market_lens_agent_stale.json").exists()
    assert not (state / "monitor/latest_persisted.json").exists()
    with runtime.writer_lock(priority=True):
        preflight()
        receipt = backend.receipt()
    assert receipt["manifest"]["generation"] == failed["generation"]
    assert receipt["proof"]["delivery_state"] == "VERIFIED_PENDING_DELIVERY"
    destination = root / "disposable-restore"
    proof = archive.restore(receipt["manifest"], destination, store.get)
    assert proof["all_hashes_verified"] and proof["workbook_verified"]
    restored = destination / checkpoint.TRACKER
    assert restored.read_bytes() == tracker.read_bytes() == failed["snapshot"]
    assert (destination / "runtime/outbox/monitor.json").read_bytes() == (
        state / "outbox/monitor.json").read_bytes()
    book = load_workbook(restored, read_only=True)
    try:
        assert book["Open Positions"]["B2"].value == 1
        assert list(book["Trade Log"].values)[1:] == [("QA_FIXTURE", "TAKE_PARTIAL_PROFIT")]
        assert list(book["Setup Watchlist"].values) == [("header",), ("new",)]
    finally:
        book.close()


def _late_worker(root: Path, tracker: Path, runtime_dir: Path, results: Path):
    """Independent process: like a container, it never inherits the host flock."""
    from openpyxl import load_workbook
    from app.workbook_retention import save_workbook_atomically

    for path in (tracker, runtime_dir, results):
        assert path.resolve().is_relative_to(root.resolve())
    book = load_workbook(tracker)
    try:
        assert book.active["B2"].value == 2
        _write_json(root / "worker-ready", {"pid": os.getpid(), "parent": os.getppid()})
        _wait_for_file(root / "resume-late")
        book.active["B2"] = 1
        save_workbook_atomically(book, tracker)
        _write_json(runtime_dir / "monitor/latest_status.json", {"run_id": "orphan"})
        _write_json(runtime_dir / "outbox/monitor.json", {"run_id": "orphan"})
        (results / "position_monitor/orphan.md").write_text("late")
    finally:
        book.close()


def _orphan_writer(root: Path, isolated: bool):
    from openpyxl import load_workbook
    from app.workbook_retention import save_workbook_atomically
    from deploy.hetzner import archive_checkpoint as checkpoint
    from deploy.hetzner import local_write_fence as fence, run_runtime as runtime

    libc = ctypes.CDLL(None, use_errno=True)
    assert libc.prctl(36, 1, 0, 0, 0) == 0  # Adopt the worker on owner death.
    repo, state = _make_source(root)
    (state / "monitor").mkdir()
    (repo / "agent_results/position_monitor").mkdir()
    tracker = repo / checkpoint.TRACKER.removeprefix("repo/")
    revision = (state / "deployed_revision").read_text()
    backend = checkpoint.Checkpoints(repo, state, store=FakeStore(root / "fake-archive"))
    checkpoint.require_headroom = fence.require_headroom = runtime.require_headroom = lambda *_: None
    runtime.REPO, runtime.STATE, runtime.TRACKER = repo, state, tracker
    runtime.Checkpoints = lambda *_: backend
    runtime.archive_enabled = lambda: True
    runtime.output = lambda *_: revision
    runtime.require_live_preflight = lambda: _assert_locked(state / "writer.lock")
    with runtime.writer_lock():
        backend.save(revision, bootstrap=True)

    def offline_compose(*args, timeout, env):
        assert args[-3:] == ("worker", "python", "agent/position_monitor.py")
        paths = (tracker, state, repo / "agent_results")
        if isolated:
            assert str(runtime.STAGE_COMPOSE) in args
            paths = (Path(env["MARKET_LENS_STAGE_TRACKER_DIR"]) / tracker.name,
                     Path(env["MARKET_LENS_STAGE_RUNTIME_DIR"]),
                     Path(env["MARKET_LENS_STAGE_RESULTS_DIR"]))
        else:
            assert env is None and str(runtime.STAGE_COMPOSE) not in args
        subprocess.run([sys.executable, str(THIS_FILE), "--late-worker", str(root),
                        *map(str, paths)], check=True, close_fds=True, timeout=timeout)

    owner = os.fork()
    if owner == 0:
        try:
            runtime.run = offline_compose
            os.environ["MARKET_LENS_ISOLATE_MONITOR"] = "true" if isolated else "false"
            sys.argv = ["run_runtime.py", "monitor"]
            runtime.main()
        except BaseException:
            traceback.print_exc()
        os._exit(1)  # Normal return would mean the kill was not exercised.

    _wait_for_file(root / "worker-ready")
    worker = json.loads((root / "worker-ready").read_text())
    assert worker["parent"] == owner
    _assert_locked(state / "writer.lock")
    os.kill(owner, signal.SIGKILL)
    assert _wait_pid(owner) == -signal.SIGKILL
    with runtime.writer_lock(priority=True):
        # No change yet: current recovery legitimately sees an untouched baseline.
        fence.recover_local_write(backend, revision)
        assert not (backend.root / "local_write.json").exists()
        book = load_workbook(tracker)
        try:
            book.active["B2"] = 7
            save_workbook_atomically(book, tracker)
        finally:
            book.close()
        newer = tracker.read_bytes()
        receipt = backend.save(revision)
        (root / "resume-late").touch()
        assert _wait_pid(worker["pid"]) == 0
        _assert_locked(state / "writer.lock")
        for path in (state / "monitor/latest_status.json", state / "outbox/monitor.json",
                     repo / "agent_results/position_monitor/orphan.md"):
            assert path.exists() is not isolated
        if isolated:
            assert tracker.read_bytes() == newer
            assert backend.recover()["manifest"] == receipt["manifest"]
        else:
            assert tracker.read_bytes() != newer
            with pytest.raises(RuntimeError, match="differs from checkpoint"):
                backend.recover()
        visible = load_workbook(tracker, read_only=True)
        try:
            assert visible.active["B2"].value == (7 if isolated else 1)
        finally:
            visible.close()


def test_legacy_monitor_child_can_overwrite_a_new_lock_owner(tmp_path):
    _run_scenario(tmp_path, "--orphan-legacy")


def test_isolated_monitor_child_cannot_overwrite_a_new_lock_owner(tmp_path):
    _run_scenario(tmp_path, "--orphan-isolated")


@pytest.mark.parametrize("mode", [
    "hold", "event", "bad_outbox", "bad_dashboard", "interrupted", "stale",
    "before_replace", "after_replace", "rollback", "changed_book", "claimed",
    "rewrite_threshold", "hard_limit",
])
def test_isolated_monitor_uses_private_inputs_and_host_only_promotion(tmp_path, monkeypatch, mode):
    from openpyxl import Workbook, load_workbook
    from agent import position_monitor as monitor
    from app import agent_dashboard as dashboard, workbook_retention as retention
    from deploy.hetzner import archive_checkpoint as checkpoint, local_write_fence as fence
    from deploy.hetzner import postprocess, run_runtime as runtime, staged_monitor

    repo, state = _make_source(tmp_path)
    tracker = repo / checkpoint.TRACKER.removeprefix("repo/")
    revision = (state / "deployed_revision").read_text()
    entry = "2026-09-04T14:00:00Z"
    metadata = '{"trade_id":"qa-1"}'
    wb = Workbook()
    wb.active.title = "Open Positions"
    # These promotion cases require canonical source evidence. A missing
    # event sheet is tested separately as a blocked legacy workbook.
    for name in ("Settings", "Trade Log", "Position Events", "Update Log", "Setup Watchlist"):
        wb.create_sheet(name)
    for sheet in wb:
        sheet.append(["header"])
    wb["Settings"].append(["starting_capital_usd", 1000])
    wb.active.append(["QA", entry, 100, 100, 2, 95, 110, 120, "OPEN", 0, 0, 200, 10,
                      "fixture", None, None, None, metadata])
    wb["Trade Log"].append([entry, "BUY_SIMULATED", "QA", 100, None, 2, 1, 200, 0, 200, 0,
                            95, 110, 120, 10, None, None, None, None, metadata, "qa-1"])
    load_proof = os.getenv("MARKET_LENS_SYNTHETIC_LOAD_PROOF") == "1" and mode == "event"
    if load_proof:
        from random import Random
        from zipfile import ZipFile

        rng = Random(37)
        history = wb.create_sheet("Synthetic Retained Scan History")
        for _ in range(18_000):
            history.append([rng.randbytes(48).hex() + "x" * 920 for _ in range(16)])
    wb.save(tracker)
    wb.close()
    if load_proof:
        with ZipFile(tracker) as archive:
            expanded = sum(info.file_size for info in archive.infolist())
        compressed = tracker.stat().st_size
        assert 15 * 1024**2 < compressed < retention.DEFAULT_TRACKER_REWRITE_BYTES
        assert expanded > 256 * 1024**2
        print(f"SYNTHETIC_XLSX compressed_bytes={compressed} expanded_bytes={expanded}")
        monkeypatch.setenv("MARKET_LENS_WORKBOOK_REWRITE_BYTES", str(retention.DEFAULT_TRACKER_REWRITE_BYTES))
        monkeypatch.setenv("MARKET_LENS_WORKBOOK_HARD_LIMIT_BYTES", str(retention.DEFAULT_TRACKER_HARD_LIMIT_BYTES))
    before = tracker.read_bytes()
    backend = checkpoint.Checkpoints(repo, state, store=FakeStore(tmp_path / "fake-archive"))
    for module in (checkpoint, fence, runtime):
        monkeypatch.setattr(module, "require_headroom", lambda *_: None)
    for name, value in (("REPO", repo), ("STATE", state), ("TRACKER", tracker),
                        ("Checkpoints", lambda *_: backend), ("archive_enabled", lambda: True),
                        ("output", lambda *_: revision), ("require_live_preflight", backend.recover)):
        monkeypatch.setattr(runtime, name, value)
    with runtime.writer_lock():
        baseline = backend.save(revision, bootstrap=True)

    def forbidden(*args, **kwargs):
        pytest.fail("Synthetic monitor reached an external path")

    def outcome(position, **kwargs):
        if mode == "hold" or position["partial_taken"]:
            return monitor.MonitorResult("QA", "HOLD", 110)
        event = monitor.PositionEvent("QA", "TAKE_PARTIAL_PROFIT", "2026-09-04T14:13:00Z",
                                      110, 111, 108, 109, 1, 110, "QA", trade_id="qa-1")
        return monitor.MonitorResult("QA", "EVENT", 110, event)

    calls = []
    finalized_hash = None

    def worker(command, *, timeout, stage):
        nonlocal finalized_hash
        _assert_locked(state / "writer.lock")
        calls.append(command[1])
        assert tracker.read_bytes() == before
        assert not (state / "monitor/latest_status.json").exists()
        assert not (state / "outbox/monitor.json").exists()
        assert stage.book.parent != tracker.parent
        if command[-1] == "agent/position_monitor.py":
            settings = monitor.MonitorSettings(stage.book, stage.results, "5d", "1m", False, "")
            monkeypatch.setattr(monitor, "load_settings", lambda: settings)
            monkeypatch.setenv("MARKET_LENS_MONITOR_HEARTBEAT_PATH", str(stage.heartbeat))
            monkeypatch.setenv("MARKET_LENS_MONITOR_NOTIFICATION_OUTBOX", str(stage.outbox))
            monitor.main()
            if mode in {"bad_outbox", "claimed"}:
                payload = json.loads(stage.outbox.read_text())
                patch = {"run_id": "old"} if mode == "bad_outbox" else {"attempt_id": "prior"}
                _write_json(stage.outbox, {**payload, **patch})
            return
        assert command == ["python", "deploy/hetzner/postprocess.py", "--finalized-tracker"]
        if load_proof:
            finalized_hash = hashlib.sha256(stage.book.read_bytes()).hexdigest()
            assert json.loads(stage.outbox.read_text())["tracker_after"] == finalized_hash
        if mode == "interrupted":
            raise RuntimeError("interrupted after evaluation")
        monkeypatch.setattr(postprocess, "Path", lambda _: stage.root)
        if mode in {"rewrite_threshold", "hard_limit"}:
            size = stage.book.stat().st_size
            assert len(before) < size
            finalized_hash = hashlib.sha256(stage.book.read_bytes()).hexdigest()
            assert json.loads(stage.outbox.read_text())["tracker_after"] == finalized_hash
            monkeypatch.setenv("MARKET_LENS_WORKBOOK_REWRITE_BYTES", str(size))
            monkeypatch.setenv("MARKET_LENS_WORKBOOK_HARD_LIMIT_BYTES",
                               str(size if mode == "hard_limit" else size + 1))
            monkeypatch.setattr(retention, "_publish_workbook", forbidden)
        postprocess.main(finalized_tracker="--finalized-tracker" in command)
        if mode == "rewrite_threshold" or load_proof:
            assert hashlib.sha256(stage.book.read_bytes()).hexdigest() == finalized_hash
        if mode == "changed_book":
            stage.book.write_bytes(stage.book.read_bytes() + b"postprocess changed candidate")
        if mode == "bad_dashboard":
            _write_json(stage.results / "dashboard_snapshot.json", {"status": "ok"})
        if mode == "stale":
            tracker.write_bytes(b"newer writer")

    def pending(kind):
        assert kind == "monitor"
        assert backend.receipt()["proof"]["delivery_state"] == "VERIFIED_PENDING_DELIVERY"
        raise runtime.RuntimeDeliveryFailure("delivery deliberately withheld")

    monkeypatch.setattr(runtime, "run", forbidden)
    monkeypatch.setattr(runtime, "worker", worker)
    monkeypatch.setattr(runtime, "deliver", pending)
    monkeypatch.setattr(monitor, "monitor_position", outcome)
    monkeypatch.setattr(monitor, "fetch_intraday_frame", forbidden)
    monkeypatch.setattr(monitor, "send_position_event_notifications", forbidden)
    monkeypatch.setattr(dashboard, "sector_map", lambda: {})
    monkeypatch.setattr(dashboard, "company_name_for", lambda _: "Fixture")
    monkeypatch.setattr(staged_monitor, "CONTAINER_HISTORY", repo / "agent_results")
    monkeypatch.setenv("MARKET_LENS_ISOLATE_MONITOR", "true")
    monkeypatch.setattr(sys, "argv", ["run_runtime.py", "monitor"])

    class Interrupted(BaseException):
        # A bounded process-death simulation: skip ordinary Exception rollback.
        pass

    canonical = state / "outbox/monitor.json"
    replace = os.replace

    def interrupted_replace(source, target, *args, **kwargs):
        if target == tracker and mode in {"before_replace", "after_replace"}:
            assert json.loads(canonical.read_text())["delivery_state"] == "PREPARED"
            if mode == "after_replace":
                replace(source, target, *args, **kwargs)
            raise Interrupted("host publication interrupted")
        if mode == "rollback" and Path(target).parent == repo / "agent_results/position_monitor":
            assert tracker.read_bytes() != before
            raise RuntimeError("summary publication failed")
        return replace(source, target, *args, **kwargs)

    interrupted = mode in {"before_replace", "after_replace"}
    if interrupted or mode == "rollback":
        monkeypatch.setattr(os, "replace", interrupted_replace)
    successful_event = mode in {"event", "rewrite_threshold"}
    expected = {"event": "delivery deliberately withheld",
                "rewrite_threshold": "delivery deliberately withheld",
                "hard_limit": "Finalized tracker exceeds or meets the hard limit",
                "bad_outbox": "outbox differs",
                "changed_book": "outbox differs", "claimed": "outbox differs",
                "rollback": "summary publication failed",
                "bad_dashboard": "dashboard identity", "interrupted": "interrupted after",
                "stale": "baseline changed"}
    if mode == "hold":
        runtime.main()
        assert calls == ["agent/position_monitor.py"]
    elif interrupted:
        with pytest.raises(Interrupted, match="host publication interrupted"):
            runtime.main()
    else:
        with pytest.raises(RuntimeError, match=expected[mode]):
            runtime.main()
    assert not list(state.glob("monitor-stage-*"))
    assert not (state / "monitor/latest_persisted.json").exists()
    assert (state / "monitor/latest_status.json").exists() == (mode == "hold" or successful_event)
    if interrupted or mode == "rollback":
        assert (tracker.read_bytes() != before) == (mode == "after_replace")
        evidence = canonical.read_bytes()
        record = json.loads(evidence)
        assert record["delivery_state"] == "PREPARED" and record["schema_version"] == 2
        assert record["events"][0]["event"]["trade_id"] == "qa-1"
        assert monitor.monitor_outbox.recovery_status(canonical, tracker) == (
            "SAVED_NOT_RELEASED" if mode == "after_replace" else "NOT_APPLIED"
        )
        assert backend.receipt()["manifest"] == baseline["manifest"]
        assert (backend.root / "local_write.json").exists()
        with pytest.raises(RuntimeError, match="manual reconciliation"):
            runtime.refuse_pending_monitor()
        with pytest.raises(monitor.monitor_outbox.PendingNotification):
            monitor.send_notification_outbox(canonical)
        assert canonical.read_bytes() == evidence
        return
    assert canonical.exists() == successful_event
    if successful_event:
        envelope = json.loads(canonical.read_text())
        assert envelope["delivery_state"] == "READY"
        assert envelope["tracker_after"] == hashlib.sha256(tracker.read_bytes()).hexdigest()
        if load_proof:
            reopened = load_workbook(tracker, read_only=True)
            try:
                assert reopened["Synthetic Retained Scan History"].max_row == 18_000
                assert reopened["Open Positions"]["E2"].value == 1
            finally:
                reopened.close()
            print("SYNTHETIC_READY_SHA_AND_REOPEN=PASS")
        if mode == "rewrite_threshold":
            assert envelope["tracker_after"] == finalized_hash
        assert calls == ["agent/position_monitor.py", "deploy/hetzner/postprocess.py"]
        assert not (backend.root / "local_write.json").exists()
        assert backend.receipt()["manifest"] != baseline["manifest"]
        saved = load_workbook(tracker, read_only=True)
        try:
            assert saved.active["E2"].value == 1
            assert saved["Trade Log"]["K3"].value == 110
            assert saved["Update Log"]["F2"].value == 910
            assert saved["Update Log"]["G2"].value == 110
        finally:
            saved.close()
    else:
        assert tracker.read_bytes() == (b"newer writer" if mode == "stale" else before)
        assert backend.receipt()["manifest"] == baseline["manifest"]
        assert not (repo / "agent_results/position_monitor").exists()


@pytest.mark.parametrize("flag, message", [("1", "Invalid monitor isolation"), ("true", "verified archive")])
def test_isolation_never_silently_falls_back_to_direct_writes(tmp_path, monkeypatch, flag, message):
    from deploy.hetzner import run_runtime as runtime

    monkeypatch.setenv("MARKET_LENS_ISOLATE_MONITOR", flag)
    monkeypatch.setattr(sys, "argv", ["run_runtime.py", "monitor"])
    monkeypatch.setattr(runtime, "STATE", tmp_path)
    monkeypatch.setattr(runtime, "archive_enabled", lambda: False)
    monkeypatch.setattr(runtime, "require_live_preflight", lambda: pytest.fail("Started a writer"))
    with pytest.raises(RuntimeError, match=message):
        runtime.main()


def test_orphaned_publisher_cannot_replace_newer_verified_cursor(tmp_path):
    _run_scenario(tmp_path, "--scenario")


def test_recovered_monitor_checkpoint_blocks_stale_scanner_promotion(tmp_path):
    _run_scenario(tmp_path, "--writers")


def _run_scenario(tmp_path, role):
    process = subprocess.Popen(
        [sys.executable, str(THIS_FILE), role, str(tmp_path)], cwd=ROOT,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    try:
        try:
            stdout, stderr = process.communicate(timeout=90)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            stdout, stderr = process.communicate(timeout=5)
            pytest.fail(f"Checkpoint process scenario timed out\n{stdout}\n{stderr}")
        assert process.returncode == 0, f"Checkpoint process scenario failed\n{stdout}\n{stderr}"
    finally:
        # Also stop a child that failed before announcing its PID to the supervisor.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if process.poll() is None:
            process.communicate(timeout=5)


if __name__ == "__main__":
    sys.addaudithook(_deny_network)
    try:
        if sys.argv[1] == "--scenario":
            _scenario(Path(sys.argv[2]))
            raise SystemExit(0)
        if sys.argv[1] == "--writers":
            _competing_writers(Path(sys.argv[2]))
            raise SystemExit(0)
        if sys.argv[1] == "--late-worker":
            _late_worker(*map(Path, sys.argv[2:]))
            raise SystemExit(0)
        if sys.argv[1] in {"--orphan-legacy", "--orphan-isolated"}:
            _orphan_writer(Path(sys.argv[2]), sys.argv[1] == "--orphan-isolated")
            raise SystemExit(0)
        if sys.argv[1] == "--publisher-child":
            raise SystemExit(_publisher_child(Path(sys.argv[2]), sys.argv[3:]))
        raise ValueError("Unknown isolated process role")
    except Exception:
        traceback.print_exc()
        raise SystemExit(1)
