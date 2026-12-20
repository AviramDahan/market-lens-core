"""Proof-only gates on the standard Linux runner, with no cross-run cache."""
import json
import os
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
    with capsys.disabled():
        try:
            build = ["docker", "build", "--build-arg", f"SOURCE_REVISION={sha}",
                     "-t", tag, "-f", str(dockerfile), str(context)]
            if paired_builds:
                # Both invocations use the same base reference, Dockerfile, source and daemon.
                # No cache is imported, exported, mounted into the workload, or shared across jobs.
                def measured_build(no_cache):
                    args = ["--progress=plain", "--no-cache"] if no_cache else ["--progress=plain"]
                    started = time.monotonic()
                    subprocess.run([*build[:2], *args, *build[2:]], check=True, timeout=310)
                    elapsed = time.monotonic() - started
                    image_id = subprocess.check_output(
                        ["docker", "image", "inspect", "--format", "{{.Id}}", tag],
                        text=True, timeout=15,
                    ).strip()
                    return elapsed, image_id

                cold, cold_id = measured_build(True)
                warm, warm_id = measured_build(False)
                print(f"BUILD_CACHE_PROOF cold_s={cold:.2f} warm_s={warm:.2f} "
                      f"cold_id={cold_id} warm_id={warm_id}", flush=True)
                assert warm_id == cold_id
            else:
                subprocess.run(build, check=True, timeout=310)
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
