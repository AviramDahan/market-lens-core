"""Proof-only gates on the standard Linux runner, with no cross-run cache."""
import json
import os
import re
import subprocess
import time
from pathlib import Path

import pytest


def test_finalized_tracker_at_worker_limits(tmp_path, capsys):
    scope = (
        os.getenv("GITHUB_REPOSITORY"), os.getenv("RUNNER_ENVIRONMENT"),
        os.getenv("GITHUB_EVENT_NAME"), os.getenv("GITHUB_HEAD_REF"),
        os.getenv("GITHUB_BASE_REF"), os.getenv("GITHUB_JOB"),
    )
    original = (
        "AviramDahan/market-lens-core", "github-hosted", "pull_request",
        "dot/validate-finalized-monitor-tracker-20261219",
        "dot/reserve-staged-monitor-alert-20261213", "source-qa",
    )
    benchmark = (*original[:3], "codex/marketlens-warm-proof", original[3], original[5])
    if scope not in (original, benchmark):
        pytest.skip("Only the designated drafts run the resource proof")
    paired_builds = scope == benchmark
    if paired_builds:
        pr = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["pull_request"]
        if (pr["head"]["repo"]["full_name"] != original[0]
                or pr["base"]["repo"]["full_name"] != original[0]
                or not pr["draft"]):
            pytest.skip("The warm proof is limited to the same-repository draft")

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
    diagnostic_tag = f"{tag}-diagnostic"

    def build_image(target, *, cold=False):
        options = ["--no-cache"] if cold else []
        started = time.monotonic()
        subprocess.run(
            ["docker", "build", "--progress=plain", *options, "--build-arg", f"SOURCE_REVISION={sha}",
             "-t", target, "-f", str(dockerfile), str(context)],
            check=True, timeout=310,
        )
        elapsed = time.monotonic() - started
        info = subprocess.check_output(
            ["docker", "image", "inspect", "--format",
             '{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}}', target],
            text=True, timeout=15,
        ).split()
        assert len(info) == 2 and re.fullmatch(r"sha256:[0-9a-f]{64}", info[0]) and info[1] == sha
        return elapsed, info[0]

    with capsys.disabled():
        try:
            cold, trusted_id = build_image(tag, cold=paired_builds)
            print(f"LOAD_PROOF tested_checkout={sha} image_id={trusted_id}", flush=True)
            subprocess.run(
                ["docker", "run", "--name", name, "--rm", "--pull=never",
                 "--network=none", "--read-only", "--cap-drop=ALL",
                 "--security-opt=no-new-privileges", "--memory=2500m",
                 "--memory-swap=2500m", "--cpus=2.5", "--pids-limit=256",
                 "--tmpfs", "/tmp:size=1024m", "--tmpfs", "/app/data:size=64m",
                 "--tmpfs", "/app/charts:size=128m", "--tmpfs", "/app/.yfinance-cache:size=64m",
                 "-e", "MPLCONFIGDIR=/tmp/matplotlib", "-e", "XDG_CACHE_HOME=/tmp/.cache",
                 "-e", "MARKET_LENS_SYNTHETIC_LOAD_PROOF=1",
                 trusted_id, "sh", "-c", script],
                check=True, timeout=210,
            )
            if paired_builds:
                # Run diagnostics only after the complete load proof, under a different tag.
                # The warm output is never trusted, executed or shared across jobs.
                warm, warm_id = build_image(diagnostic_tag)
                print(f"BUILD_CACHE_DIAGNOSTIC cold_s={cold:.2f} warm_s={warm:.2f} "
                      f"cold_id={trusted_id} warm_id={warm_id} same_id={warm_id == trusted_id}",
                      flush=True)
        finally:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=10)
            subprocess.run(["docker", "image", "rm", tag], capture_output=True, timeout=10)
            if paired_builds:
                subprocess.run(["docker", "image", "rm", diagnostic_tag], capture_output=True, timeout=10)
