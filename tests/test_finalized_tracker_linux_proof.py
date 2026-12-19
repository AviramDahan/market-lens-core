"""Proof-only gate for the #37 draft on the public, standard Linux runner."""
import os
import subprocess
from pathlib import Path

import pytest


def test_finalized_tracker_at_worker_limits(tmp_path, capsys):
    scope = (
        os.getenv("GITHUB_REPOSITORY"), os.getenv("RUNNER_ENVIRONMENT"),
        os.getenv("GITHUB_EVENT_NAME"), os.getenv("GITHUB_HEAD_REF"),
        os.getenv("GITHUB_BASE_REF"), os.getenv("GITHUB_JOB"),
    )
    if scope != (
        "AviramDahan/market-lens-core", "github-hosted", "pull_request",
        "dot/validate-finalized-monitor-tracker-20261219",
        "dot/reserve-staged-monitor-alert-20261213", "source-qa",
    ):
        pytest.skip("Only the #37 draft runs the resource proof")

    root = Path(__file__).resolve().parents[1]
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    # Use only tracked source. No checkout metadata, runtime mounts or runner secrets.
    archive = tmp_path / "source.tar"
    subprocess.run(["git", "archive", "-o", str(archive), sha], check=True, cwd=root)
    context = tmp_path / "context"
    context.mkdir()
    subprocess.run(["tar", "-xf", str(archive), "-C", str(context)], check=True)
    dockerfile = context / "Dockerfile.proof"
    dockerfile.write_text(
        (context / "deploy/hetzner/Dockerfile.runtime").read_text()
        + "\nRUN pip install --no-cache-dir pytest\nCOPY deploy/ deploy/\nCOPY tests/ tests/\n"
    )
    tag = f"marketlens37-load-proof:{sha[:12]}"
    script = """
set -eu
test "$(cat /sys/fs/cgroup/memory.max)" = 2621440000
test "$(ls /sys/class/net)" = lo
start=$(date +%s)
rc=0
python -B -m pytest -q -s -p no:cacheprovider \
 'tests/test_checkpoint_publisher_processes.py::test_isolated_monitor_uses_private_inputs_and_host_only_promotion[event]' || rc=$?
echo "LOAD_PROOF elapsed_seconds=$(($(date +%s)-start)) cgroup_peak_bytes=$(cat /sys/fs/cgroup/memory.peak) exit=$rc"
exit "$rc"
"""
    name = f"marketlens37-resource-proof-{sha[:12]}"
    with capsys.disabled():
        try:
            subprocess.run(
                ["docker", "build", "--build-arg", f"SOURCE_REVISION={sha}",
                 "-t", tag, "-f", str(dockerfile), str(context)],
                check=True, timeout=310,
            )
            print(f"LOAD_PROOF tested_checkout={sha}", flush=True)
            subprocess.run(
                ["docker", "run", "--name", name, "--rm", "--pull=never",
                 "--network=none", "--read-only", "--cap-drop=ALL",
                 "--security-opt=no-new-privileges", "--memory=2500m",
                 "--memory-swap=2500m", "--cpus=2.5", "--pids-limit=256",
                 "--tmpfs", "/tmp:size=1024m", "--tmpfs", "/app/data:size=64m",
                 "--tmpfs", "/app/charts:size=128m", "--tmpfs", "/app/.yfinance-cache:size=64m",
                 "-e", "MPLCONFIGDIR=/tmp/matplotlib", "-e", "XDG_CACHE_HOME=/tmp/.cache",
                 "-e", "MARKET_LENS_SYNTHETIC_LOAD_PROOF=1",
                 tag, "sh", "-c", script],
                check=True, timeout=210,
            )
        finally:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=10)
            subprocess.run(["docker", "image", "rm", tag], capture_output=True, timeout=10)
