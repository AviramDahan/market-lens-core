"""Bound the shared host's unused Docker build cache without touching images or volumes."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:  # Unit tests also run on Windows.
    fcntl = None

try:
    from .notify_ops import send_runtime_alert, env_value
except ImportError:
    from notify_ops import send_runtime_alert, env_value


STATE = Path("/home/trader/market-lens-runtime-state/maintenance")
ACTIVE_UNITS = ("market-lens-scanner.service", "market-lens.service")
TRIGGER_CACHE_GB = 8.0
TRIGGER_FREE_GB = 20.0
MIN_FREE_GB = 12.0
MAX_CACHE = "6gb"
RESERVED_CACHE = "2gb"
MIN_AGE = "48h"
PRESSURE_FREE_GB = 14.0
SIZE_UNITS = {"B": 1, "KB": 1000, "MB": 1000**2, "GB": 1000**3,
              "TB": 1000**4, "KIB": 1024, "MIB": 1024**2, "GIB": 1024**3}


def parse_size(value: str) -> int:
    match = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)\s*", value)
    if not match or match.group(2).upper() not in SIZE_UNITS:
        raise ValueError(f"Unrecognized Docker size: {value!r}")
    return int(float(match.group(1)) * SIZE_UNITS[match.group(2).upper()])


def cache_bytes() -> int:
    for attempt in range(2):
        try:
            result = subprocess.run(
                ["docker", "system", "df", "--format", "{{json .}}"],
                check=True, capture_output=True, text=True, timeout=60,
            )
            break
        except subprocess.TimeoutExpired:
            print(f"Docker disk inventory timed out (attempt {attempt + 1}/2)", file=sys.stderr, flush=True)
            if attempt:
                raise
    for line in result.stdout.splitlines():
        row = json.loads(line)
        if row.get("Type") == "Build Cache":
            return parse_size(row["Size"])
    raise RuntimeError("Docker build-cache size is unavailable")


def busy_reason() -> str | None:
    for unit in ACTIVE_UNITS:
        result = subprocess.run(
            ["systemctl", "is-active", unit], capture_output=True, text=True, timeout=10,
        )
        if result.stdout.strip() in {"active", "activating", "reloading"}:
            return f"{unit} is running"
        if result.stdout.strip() == "failed":
            # A dead failed unit must not permanently block disk recovery.
            pid = subprocess.run(["systemctl", "show", unit, "--property=MainPID", "--value"],
                                 capture_output=True, text=True, timeout=10)
            if getattr(pid, "returncode", 1) == 0 and pid.stdout.strip() == "0":
                continue
        if result.stdout.strip() != "inactive":
            return f"{unit} activity could not be confirmed"
    # The builder is shared with AI Trader. Never prune while either app builds.
    for process in Path("/proc").iterdir():
        if not process.name.isdigit():
            continue
        try:
            args = (process / "cmdline").read_bytes().decode("utf-8", "replace").split("\0")
        except (OSError, PermissionError):
            continue
        executable = Path(args[0]).name if args else ""
        if executable in {"docker", "docker-compose", "buildx", "buildctl"} and "build" in args[1:]:
            return "a Docker build is running"
    return None


def free_bytes() -> int:
    return shutil.disk_usage("/").free


def prune_cache(*, pressure: bool = False) -> None:
    # Do not use docker system prune: that also selects images, networks and containers.
    subprocess.run(
        ["docker", "buildx", "prune", "--filter", f"until={'2h' if pressure else MIN_AGE}",
         "--min-free-space", str(int(TRIGGER_FREE_GB * 1024**3)),
         "--max-used-space", "3gb" if pressure else MAX_CACHE,
         "--reserved-space", "1gb" if pressure else RESERVED_CACHE, "--force"],
        check=True, capture_output=True, text=True, timeout=600,
    )


def record_result(result: dict) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    destination = STATE / "build-cache-last.json"
    temporary = destination.with_suffix(".tmp")
    temporary.write_text(json.dumps(result, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(destination)


def maintenance_once() -> dict:
    before_free = free_bytes()
    before_cache = cache_bytes()
    result = {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "free_bytes_before": before_free,
        "cache_bytes_before": before_cache,
    }
    busy = busy_reason()
    if busy:
        result.update(status="skipped_busy", reason=busy)
    elif before_cache < TRIGGER_CACHE_GB * 1000**3 and before_free >= TRIGGER_FREE_GB * 1024**3:
        result.update(status="skipped_below_threshold")
    else:
        if before_free < PRESSURE_FREE_GB * 1024**3:
            # Docker protects in-use records. Only disposable build cache is
            # eligible; running images, volumes and unique history are never selected.
            prune_cache(pressure=True)
            result["pressure_policy"] = "UNUSED_CACHE_2H_3GB_1GB_FLOOR"
        else:
            prune_cache()
        result.update(status="pruned")
    result["free_bytes_after"] = free_bytes()
    result["cache_bytes_after"] = cache_bytes()
    if (not busy and result["free_bytes_after"] < TRIGGER_FREE_GB * 1024**3
            and env_value("MARKET_LENS_COLD_BACKUP_ARCHIVE_ENABLED").lower() == "true"):
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from deploy.hetzner.cold_backups import archive_once
        result["cold_backups"] = archive_once()
        result["free_bytes_after"] = free_bytes()
    result["capacity_target_met"] = result["free_bytes_after"] >= TRIGGER_FREE_GB * 1024**3
    if not busy and env_value("MARKET_LENS_IMAGE_RETENTION_ENABLED").lower() == "true":
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from deploy.hetzner.image_retention import retention_once
        result["image_retention"] = retention_once()
        if result["image_retention"].get("removed"):
            result["free_bytes_after"] = free_bytes()
            result["capacity_target_met"] = result["free_bytes_after"] >= TRIGGER_FREE_GB * 1024**3
    if (not busy and not result["capacity_target_met"]
            and env_value("MARKET_LENS_CLOSED_STAGE_ARCHIVE_ENABLED").lower() == "true"):
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from deploy.hetzner.closed_stage_archives import archive_once as archive_stages
        result["closed_stages"] = archive_stages()
        if result["closed_stages"].get("archived_bytes", 0):
            result["free_bytes_after"] = free_bytes()
            result["capacity_target_met"] = result["free_bytes_after"] >= TRIGGER_FREE_GB * 1024**3
    cold_policy_held = (
        result["free_bytes_after"] >= PRESSURE_FREE_GB * 1024**3
        and (result.get("cold_backups") or {}).get("status") in {
            "NO_OFFLOAD_NEEDED", "RETAINED_NO_SAFE_CANDIDATES", "DEFERRED_MARKET_WINDOW"}
    )
    if cold_policy_held and not result["capacity_target_met"]:
        result["capacity_status"] = "RESERVE_HEALTHY_COLD_POLICY_HELD"
    record_result(result)
    if result["free_bytes_after"] < MIN_FREE_GB * 1024**3:
        send_runtime_alert("maintenance", "DISK_LOW")
    elif (result["status"] == "pruned"
          and not cold_policy_held
          and result["free_bytes_after"] < TRIGGER_FREE_GB * 1024**3
          and result["free_bytes_after"] - before_free < 512 * 1024**2):
        send_runtime_alert("maintenance", "MAINTENANCE_INEFFECTIVE")
    return result


def main() -> int:
    if fcntl is None:
        raise RuntimeError("Build-cache maintenance requires Linux flock")
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "build-cache.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Build-cache maintenance already running")
            return 0
        try:
            if env_value("MARKET_LENS_OPERATIONAL_GUARDS_ENABLED").lower() == "true":
                sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
                from deploy.hetzner.operational_guards import inspect_operations
                print(json.dumps(inspect_operations(), sort_keys=True), flush=True)
            result = maintenance_once()
        except Exception as exc:
            failure = {"checked_at": datetime.now(timezone.utc).isoformat(),
                       "status": "failed", "error_type": type(exc).__name__}
            if isinstance(exc, subprocess.TimeoutExpired):
                # Do not dump command arguments: some callers can carry private paths.
                failure["command"] = " ".join(exc.cmd[:3]) if isinstance(exc.cmd, (list, tuple)) else "unknown"
                print(f"Maintenance timeout: {failure['command']} after {exc.timeout}s", file=sys.stderr)
            record_result(failure)
            send_runtime_alert("maintenance", "MAINTENANCE_FAILED")
            print(f"Build-cache maintenance failed: {type(exc).__name__}", file=sys.stderr)
            return 1
        print(json.dumps(result, sort_keys=True))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
