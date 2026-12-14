"""Proof-only PR: build exact #35 sources, boot on internal Linux Docker and verify synthetic recovery."""
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

import test_isolated_compose_smoke as fixture


CANDIDATE = "b94d449279d8a1e6c44db63c42c94729ea402aab"
BASE = "dot/check-isolated-holdings-copy-20261213"
HEAD = "dot/prove-marketlens-35-linux-20261214"
PINNED = {
    "agent": "7a288ad3fe82a5f7721c33b10e9a6af6af613426",
    "app": "29981031c32faa872f2db4a6e1e47780260fa0d6",
    "deploy/hetzner": "b3b1fe4f058da3ed0ae7c00b12a5aac43de8e821",
    "config.yaml": "b447c0b017718ebe0af96555d0268dbdc6b1f63e",
    "pyproject.toml": "0d8a0df9a649e7b524621fd2d4aac922d236c629",
}


def test_exact_candidate_linux_smoke(tmp_path, capsys):
    if (os.getenv("GITHUB_EVENT_NAME"), os.getenv("GITHUB_BASE_REF"),
            os.getenv("GITHUB_HEAD_REF")) != ("pull_request", BASE, HEAD):
        pytest.skip("Dedicated non-release proof PR only")
    assert (os.getenv("GITHUB_ACTIONS"), os.getenv("GITHUB_REPOSITORY"),
            os.getenv("RUNNER_ENVIRONMENT"), os.getenv("GITHUB_JOB"), sys.platform) == (
        "true", "AviramDahan/market-lens-core", "github-hosted", "source-qa", "linux"
    )
    assert Path("/var/run/docker.sock").is_socket()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=fixture.ROOT, timeout=15)

    context = tmp_path / "build"
    for name, oid in PINNED.items():
        assert git("rev-parse", "HEAD:" + name).decode().strip() == oid, name
    runtime = "deploy/hetzner/"
    dockerfiles = ("Dockerfile.runtime", "Dockerfile.web.runtime")
    allowed = ("agent", "app", "config.yaml", "pyproject.toml",
               *(runtime + x for x in (*dockerfiles, *(f + ".dockerignore" for f in dockerfiles),
                 "postprocess.py", "smoke_worker.py", "compose.runtime.yaml")))
    for entry in git("ls-tree", "-r", "-z", "HEAD", "--", *allowed).decode().split("\0"):
        if not entry:
            continue
        metadata, name = entry.split("\t")
        mode, kind, oid = metadata.split()
        target = context / name
        assert mode == "100644" and kind == "blob" and target.resolve().is_relative_to(context)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(git("cat-file", "blob", oid))

    repo, state = fixture.make_fixture(tmp_path / "fixture")
    (state / "deployed_revision").write_text(CANDIDATE)
    private, db = tmp_path / "private", tmp_path / "db"
    for path in (private / "agent_tracker", private / "agent_results", private / "runtime", db):
        path.mkdir(parents=True)
    source_tracker = repo / "agent_tracker" / fixture.TRACKER
    worker_tracker = private / "agent_tracker" / fixture.TRACKER
    worker_tracker.write_bytes(source_tracker.read_bytes())
    payload = fixture.isolated_compose(context, repo, state, private, db)
    for spec in payload["services"].values():
        spec["build"]["args"]["SOURCE_REVISION"] = CANDIDATE
    config = tmp_path / "compose.json"
    config.write_text(json.dumps(payload))
    project = "mlproof" + uuid.uuid4().hex[:12]
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "DOCKER_CONFIG": str(tmp_path / "empty"),
           "DOCKER_HOST": "unix:///var/run/docker.sock"}

    def docker(*args, timeout=55):
        process = subprocess.run(["docker", *args], cwd=tmp_path, env=env,
                                 capture_output=True, text=True, timeout=timeout)
        assert process.returncode == 0, process.stdout[-1000:] + process.stderr[-2400:]
        return process.stdout

    def compose(*args, **kwargs):
        return docker("compose", "-p", project, "-f", str(config), *args, **kwargs)

    rendered = json.loads(compose("config", "--format", "json"))
    assert set(rendered["services"]) == {"web", "worker"}
    assert set(rendered["networks"]) == {"fixture"} and rendered["networks"]["fixture"]["internal"]
    for service in rendered["services"].values():
        assert service["read_only"] and not service.get("ports") and not service.get("env_file")
        assert set(service["networks"]) == {"fixture"}
        for mount in service["volumes"]:
            assert mount["type"] == "bind" and Path(mount["source"]).resolve().is_relative_to(tmp_path)

    digest = fixture.archive.sha256(source_tracker)
    try:
        compose("build", "web", "worker", timeout=420)
        image_ids = {}
        for role in ("web", "worker"):
            im = json.loads(docker("image", "inspect", f"{project}-{role}"))[0]
            assert im["Config"]["Labels"]["org.opencontainers.image.revision"] == CANDIDATE
            image_ids[role] = im["Id"]
        compose("up", "-d", "--no-build", "--pull", "never", "web")
        web = json.loads(docker("inspect", compose("ps", "-q", "web").strip()))[0]
        network = rendered["networks"]["fixture"]["name"]
        assert web["Image"] == image_ids["web"] and not web["HostConfig"]["PortBindings"]
        assert set(web["NetworkSettings"]["Networks"]) == {network}
        assert json.loads(docker("network", "inspect", network))[0]["Internal"] is True
        run = ("run", "--rm", "--no-deps", "--pull", "never", "worker", "python")
        output = compose(*run, "deploy/hetzner/smoke_worker.py", timeout=100)
        assert "Runtime worker Chromium and web connectivity OK" in output
        trace = compose(*run, "-c", fixture.HEALTH_TRACE, timeout=60)
        assert CANDIDATE in trace and "Health trace redirect:" not in trace
        probe = """import os, pathlib
p = pathlib.Path('/app/runtime/proof-write')
p.write_text('synthetic worker roundtrip')
print(f'{os.getuid()}:{os.getgid()}')
"""
        uid_gid = compose(*run, "-c", probe).strip()
        host_path = private / "runtime/proof-write"
        st = host_path.stat()
        assert uid_gid == f"{st.st_uid}:{st.st_gid}"
        assert host_path.read_text() == "synthetic worker roundtrip"
        assert fixture.archive.sha256(source_tracker) == fixture.archive.sha256(worker_tracker) == digest
        with capsys.disabled():
            print(f"ML35_LINUX_SMOKE candidate={CANDIDATE} chromium=verified worker_host_write=verified "
                  f"uid_gid={uid_gid} images={image_ids}", flush=True)
    finally:
        compose("down", "--timeout", "5", "--rmi", "local", timeout=60)
