"""Prove the actual two-Dockerfile change on disposable data against the measured #26 inventories."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import ExitStack
from pathlib import Path

import pytest
from openpyxl import load_workbook

import test_isolated_compose_smoke as fixture

BASE = "dot/cache-app-dependency-layers-20261213"
HEAD = "dot/prove-cached-runtime-images-20261213"
PIN = "7de9cccd6dd8c568bf89923eda4e623b5eb4106e"
INPUTS = {
    "agent": "df461e2ad56a04786f2ea0d8aa46db550fa85463",
    "app": "940c615eb1b50086150daffa430970ab4f99bc2a",
    "config.yaml": "b447c0b017718ebe0af96555d0268dbdc6b1f63e",
    "deploy/hetzner": "af29865940245c81abbe59dd5dfab089af5a997f",
    "pyproject.toml": "0d8a0df9a649e7b524621fd2d4aac922d236c629",
    "tests/test_isolated_compose_smoke.py": "4f252720d4f1b879bd92794d5670ff9757256595"
}
EXPECTED_DOCKERFILES = {
    "web": "eb1c7a0d9b60167df0daffef19b1bf848d7e7efd11d82e3a3abe8085122896ff",
    "worker": "ed34f4e116b884076b6032fcbd1c574c79cbaa9b7e9f6d2f03a0682c7552131c"
}
EXPECTED_BASES = [
    "python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34",
    "python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"
]
EXPECTED_INVENTORY = "de1a8f081b4d34bd42ab3c94d4dc2df88681658e70953f6d3e3a9e64d7248838"
APP_SHA = "7408caf383b6f7d9a4033fea0fd2a613c78e1c58266b688a7203412b7dc81ca4"
EDIT_SHA = "8bcc235c2a817da048371536e13e36e7319a6deed2bda2bcb7b80415e7467208"
ROOT = fixture.ROOT
TRACKER = fixture.TRACKER
archive = fixture.archive
ROLES = ("web", "worker")
APP_FILE = "app/static/agent.js"
MARKER = b"\n// Non-deployable fixture: measure an application-only cache miss.\n"
INVENTORY = """
import hashlib, importlib.metadata as md, json, pathlib, platform
def sha(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()
print(json.dumps(dict(
    app=sha('/app/app/static/agent.js'),
    interpreter=platform.python_version(),
    python=sorted((d.metadata['Name'], d.version) for d in md.distributions()),
    debian=sorted((v.splitlines()[0], next((x for x in v.splitlines() if x.startswith('Version:')), ''))
                  for v in pathlib.Path('/var/lib/dpkg/status').read_text().split('\\n\\n') if v.strip()),
    browsers=sorted(p.name for p in pathlib.Path('/root/.cache/ms-playwright').glob('chromium*')),
)))
"""


def make_fixture(root):
    repo, state = fixture.make_fixture(root)
    (state / "deployed_revision").write_text(PIN)
    return repo, state


def prove_disposable_restore(tmp_path, capsys):
    repo, state = make_fixture(tmp_path / "source")
    original = {name: archive.sha256(path) for name, path in archive.recovery_files(repo, state).items()}
    assert len(original) == 6
    spool, restored = tmp_path / "spool", tmp_path / "restored"
    # Exclusive fixture, no runtime writer. Always restore to a different directory.
    bundle = archive.freeze(repo, state, spool, source_revision=PIN)
    manifest = json.loads((bundle / "manifest.json").read_text())

    def fetch(generation, name, destination):
        assert generation == bundle.name and name == Path(name).name
        shutil.copyfile(bundle / name, destination)

    proof = archive.restore(manifest, restored, fetch)
    assert proof["all_hashes_verified"] and proof["workbook_verified"]
    assert proof["generation"] == bundle.name
    assert (restored / "runtime/deployed_revision").read_text() == PIN
    for name, digest in original.items():
        assert archive.sha256(restored / name) == archive.sha256(tmp_path / "source" / name) == digest
    wb = load_workbook(restored / "repo/agent_tracker" / TRACKER, read_only=True)
    try:
        ledger = list(wb["Trade Log"].values)[1:]
        cash = 1000 + sum(row[4] - row[3] for row in ledger)
        price, remaining = list(wb["Open Positions"].values)[1][3:]
        dashboard = json.loads((restored / "repo/agent_results/dashboard_snapshot.json").read_text())
        assert (cash, price * remaining) == (dashboard["cash"], dashboard["exposure"]) == (910, 110)
    finally:
        wb.close()
    with capsys.disabled():
        print(f"\nFixture-only restore: {len(original)} hashes verified; cash=910, exposure=110")


def copy_pinned_inputs(context):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT, timeout=10)

    for name, expected in INPUTS.items():
        assert git("rev-parse", "HEAD:" + name).decode().strip() == expected
    # Never send the runner's checkout metadata, credentials, env files, test
    # directory or untracked data to the builder.
    dockerfiles = ("Dockerfile.runtime", "Dockerfile.web.runtime")
    files = (*dockerfiles, *(name + ".dockerignore" for name in dockerfiles),
             "postprocess.py", "smoke_worker.py", "compose.runtime.yaml")
    paths = ["app", "agent", "config.yaml", "pyproject.toml",
             *("deploy/hetzner/" + name for name in files)]
    for entry in git("ls-tree", "-r", "-z", "HEAD", "--", *paths).decode().split("\0"):
        if not entry:
            continue
        header, name = entry.split("\t", 1)
        mode, kind, sha = header.split()
        target = context / name
        assert mode == "100644" and kind == "blob" and target.resolve().is_relative_to(context)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(git("cat-file", "blob", sha))


def build_evidence(progress):
    """Keep a few allowlisted BuildKit fields, not package URLs or full build logs."""
    steps = {}
    for step, command in re.findall(r"^(#\d+) \[[^\]]+\] RUN pip install (.+)$", progress, re.M):
        role = "worker" if "playwright" in command else "web"
        status = re.search(rf"^{step} (CACHED|DONE [0-9.]+s)$", progress, re.M)
        steps[role] = status[1] if status else "unknown"
    bases = sorted(set(re.findall(
        r"\bFROM (?:docker.io/library/)?(python:3\.1[12]-slim@sha256:[0-9a-f]{64})", progress)))
    return {"pip_steps": steps, "base_refs": bases}


def test_cached_runtime_image_proof(tmp_path, capsys):
    if (os.getenv("GITHUB_EVENT_NAME"), os.getenv("GITHUB_BASE_REF"), os.getenv("GITHUB_HEAD_REF")) != (
        "pull_request", BASE, HEAD
    ):
        pytest.skip("Single, isolated proof PR only")
    assert os.environ["GITHUB_ACTIONS"] == "true" and os.environ["RUNNER_ENVIRONMENT"] == "github-hosted"
    assert os.environ["GITHUB_REPOSITORY"] == "AviramDahan/market-lens-core"
    assert os.environ["GITHUB_JOB"] == "source-qa" and sys.platform == "linux"
    assert Path("/var/run/docker.sock").is_socket()

    def log(**row):
        with capsys.disabled():
            print("\nML_PROOF " + json.dumps(row, sort_keys=True), flush=True)

    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "DOCKER_CONFIG": str(tmp_path / "empty"),
           "DOCKER_HOST": "unix:///var/run/docker.sock"}

    def docker(*args, timeout=45, progress=False):
        result = subprocess.run(["docker", *args], cwd=tmp_path, env=env,
                                capture_output=True, text=True, timeout=timeout)
        assert not result.returncode, result.stdout[-900:] + result.stderr[-1500:]
        return result.stdout + "\n" + result.stderr if progress else result.stdout

    # Fail before any build if the source, runtime or shared fixture has changed.
    pristine = tmp_path / "pristine"
    copy_pinned_inputs(pristine)
    start = time.monotonic()
    prove_disposable_restore(tmp_path / "recovery", capsys)
    log(phase="fixture_restore", elapsed=round(time.monotonic() - start, 3),
        revision=PIN, verified_inputs=INPUTS)

    initial_repo, initial_state = make_fixture(tmp_path / "original")
    inventory = {}
    original_hash = archive.sha256(initial_repo / "agent_tracker" / TRACKER)

    def variant(case, *, edit):
        root = tmp_path / case
        context = shutil.copytree(pristine, root / "context")
        if edit:
            path = context / APP_FILE
            path.write_bytes(path.read_bytes() + MARKER)
        sha = archive.sha256(context / APP_FILE)
        assert sha == (EDIT_SHA if edit else APP_SHA)
        revision = f"qa-only-edit-{sha[:12]}" if edit else PIN
        repo = shutil.copytree(initial_repo, root / "fixture")
        state = shutil.copytree(initial_state, root / "state")
        private = root / "private"
        shutil.copytree(repo / "agent_tracker", private / "agent_tracker")
        (private / "runtime").mkdir()
        (private / "agent_results").mkdir()
        db = root / "db"
        db.mkdir()
        project = "mltiming" + uuid.uuid4().hex[:12]
        config = root / "compose.json"
        payload = fixture.isolated_compose(context, repo, state, private, db)
        for spec in payload["services"].values():
            assert not spec.get("image")
            spec["build"]["args"]["SOURCE_REVISION"] = revision
        config.write_text(json.dumps(payload))

        def compose(*args, **kwargs):
            return docker("compose", "-p", project, "-f", str(config), *args, **kwargs)

        rendered = json.loads(compose("config", "--format", "json"))
        assert set(rendered["services"]) == set(ROLES)
        assert set(rendered["networks"]) == {"fixture"} and rendered["networks"]["fixture"]["internal"]
        for service in rendered["services"].values():
            assert not service.get("ports") and set(service["networks"]) == {"fixture"}
            assert service["read_only"] and not service.get("env_file")
            for mount in service["volumes"]:
                assert mount["type"] == "bind" and Path(mount["source"]).resolve().is_relative_to(root)
        dockerfiles = {role: archive.sha256(context / payload["services"][role]["build"]["dockerfile"])
                       for role in ROLES}
        assert dockerfiles == EXPECTED_DOCKERFILES
        cleanup.callback(compose, "down", "--timeout", "5", "--rmi", "local", timeout=60)
        start = time.monotonic()
        trace = compose("--progress", "plain", "build", "web", "worker", timeout=330, progress=True)
        build = round(time.monotonic() - start, 3)
        verify_start = time.monotonic()
        ids = {}
        for role in ROLES:
            image = json.loads(docker("image", "inspect", f"{project}-{role}"))[0]
            assert image["Config"]["Labels"]["org.opencontainers.image.revision"] == revision
            assert re.fullmatch(r"sha256:[a-f0-9]{64}", image["Id"])
            ids[role] = image["Id"]
            snapshot = json.loads(docker("run", "--network", "none", "--read-only", "--rm", "--entrypoint",
                                         "python", image["Id"], "-B", "-c", INVENTORY))
            assert snapshot.pop("app") == sha
            snapshot["base_layers"] = image["RootFS"]["Layers"][:4]
            assert len(snapshot["base_layers"]) == 4
            assert role == "web" or snapshot["browsers"]
            assert inventory.setdefault(role, snapshot) == snapshot, "Dependency drift, cannot compare"
        digest = hashlib.sha256(json.dumps(inventory, sort_keys=True).encode()).hexdigest()
        evidence = build_evidence(trace)
        assert evidence["base_refs"] == EXPECTED_BASES
        assert digest == EXPECTED_INVENTORY, "Resolved inventory changed since the paired benchmark"
        if edit:
            assert evidence["pip_steps"] == {"web": "CACHED", "worker": "CACHED"}
        log(phase="build", case=case, revision=revision, app_sha256=sha, dependency_fingerprint=digest,
            image_ids=ids, elapsed=build, inventory_seconds=round(time.monotonic() - verify_start, 3),
            dockerfiles=dockerfiles, **evidence)

        def boot(mode):
            start = time.monotonic()
            compose("up", "-d", "--no-build", "--pull", "never", "web")
            network = rendered["networks"]["fixture"]["name"]
            assert json.loads(docker("network", "inspect", network))[0]["Internal"] is True
            web = json.loads(docker("inspect", compose("ps", "-q", "web").strip()))[0]
            assert web["Image"] == ids["web"] and not web["HostConfig"]["PortBindings"]
            assert web["Config"]["Labels"]["org.opencontainers.image.revision"] == revision
            assert set(web["NetworkSettings"]["Networks"]) == {network}
            assert docker("image", "inspect", "--format", "{{.Id}}", project + "-worker").strip() == ids["worker"]
            stdout = compose("run", "--rm", "--no-deps", "--pull", "never", "worker",
                             "python", "deploy/hetzner/smoke_worker.py", timeout=100)
            assert "Runtime worker Chromium and web connectivity OK" in stdout
            assert docker("image", "inspect", "--format", "{{.Id}}", project + "-worker").strip() == ids["worker"]
            trace = compose("run", "--rm", "--no-deps", "--pull", "never", "worker",
                            "python", "-c", fixture.HEALTH_TRACE, timeout=55)
            assert revision in trace and "Health trace redirect:" not in trace
            body = compose("exec", "-T", "web", "python", "-c",
                           "import urllib.request; print(urllib.request.urlopen("
                           "'http://127.0.0.1:8000/health', timeout=5).read().decode())")
            assert json.loads(body) == {"status": "ok", "revision": revision}
            for target in (private, repo):
                assert archive.sha256(target / "agent_tracker" / TRACKER) == original_hash
            log(phase="start_and_smoke", case=case, mode=mode, elapsed=round(time.monotonic() - start, 3),
                image_ids=ids, status="verified")
            compose("down", "--timeout", "5")

        boot("post_build")
        return boot

    with ExitStack() as cleanup:
        exact = variant("candidate", edit=False)
        exact("preloaded")
        variant("app_edit", edit=True)
        exact("return_to_candidate")
    log(phase="complete", isolated_projects_removed=True)
