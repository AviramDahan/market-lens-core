"""Compare disposable release paths, not host downtime. Never run against a host checkout."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
import uuid
from contextlib import ExitStack
from pathlib import Path

import pytest

import test_isolated_compose_smoke as fixture

BASE = "dot/worker-private-origin-20261213"
HEAD = "dot/measure-preloaded-web-worker-20261213"
PIN = "0f8ff2ae229d60134379407957eae2be758e49a5"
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


def reorder(context):
    """Experiment on copies only. Keep hatch's explicit empty package, same pip and Chromium instructions."""
    assert (context / "app/__init__.py").read_bytes() == b""
    config = tomllib.loads((context / "pyproject.toml").read_text())
    assert config["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"] == ["app"]
    for name in ("Dockerfile.web.runtime", "Dockerfile.runtime"):
        path = context / "deploy/hetzner" / name
        text = path.read_text()
        before = "COPY app/ app/\nRUN pip install --no-cache-dir -e ."
        assert text.count(before) == 1
        text = text.replace(before, before.replace("app/ app/", "app/__init__.py app/__init__.py"))
        if name == "Dockerfile.runtime":
            assert text.count("COPY agent/ agent/") == 1
            text = text.replace("COPY agent/ agent/", "COPY app/ app/\nCOPY agent/ agent/")
        assert text.count("COPY app/ app/") == 1
        assert text.index("RUN pip install") < text.index("COPY app/ app/")
        path.write_text(text)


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


def test_build_progress_extracts_only_timing_and_base_digest():
    base = "python:3.12-slim@sha256:" + "a" * 64
    trace = (f"#3 [worker 1/8] FROM docker.io/library/{base}\n"
             "#4 [worker 6/8] RUN pip install -e . && python -m playwright install\n"
             "#5 [web builder 4/4] RUN pip install -e .\n"
             "#5 CACHED\n#4 0.9 package-install-output\n#4 DONE 42.3s\n")
    assert build_evidence(trace) == {
        "base_refs": [base], "pip_steps": {"web": "CACHED", "worker": "DONE 42.3s"}}
    assert build_evidence("unrecognized") == {"base_refs": [], "pip_steps": {}}


def test_order_experiment_changes_only_app_copy_boundaries(tmp_path):
    folder = tmp_path / "deploy/hetzner"
    folder.mkdir(parents=True)
    (tmp_path / "app").mkdir()
    for name in ("app/__init__.py", "pyproject.toml"):
        shutil.copyfile(fixture.ROOT / name, tmp_path / name)
    for name in ("Dockerfile.web.runtime", "Dockerfile.runtime"):
        shutil.copyfile(fixture.ROOT / "deploy/hetzner" / name, folder / name)
    reorder(tmp_path)

    def instructions(path):
        return [line for line in path.read_text().splitlines() if not line.startswith("COPY app/")]

    for path in folder.iterdir():
        original = fixture.ROOT / "deploy/hetzner" / path.name
        assert instructions(path) == instructions(original)
    assert (tmp_path / "pyproject.toml").read_bytes() == (fixture.ROOT / "pyproject.toml").read_bytes()


def test_synthetic_release_timings(tmp_path, capsys):
    if (os.getenv("GITHUB_EVENT_NAME"), os.getenv("GITHUB_BASE_REF"), os.getenv("GITHUB_HEAD_REF")) != (
        "pull_request", BASE, HEAD
    ):
        pytest.skip("Single, isolated timing PR only")
    assert os.environ["GITHUB_ACTIONS"] == "true" and os.environ["RUNNER_ENVIRONMENT"] == "github-hosted"
    assert os.environ["GITHUB_REPOSITORY"] == "AviramDahan/market-lens-core"
    assert os.environ["GITHUB_JOB"] == "source-qa" and sys.platform == "linux"
    assert Path("/var/run/docker.sock").is_socket() and fixture.REVISION == PIN

    def log(**row):
        with capsys.disabled():
            print("\nML_TIMING " + json.dumps(row, sort_keys=True), flush=True)

    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "DOCKER_CONFIG": str(tmp_path / "empty"),
           "DOCKER_HOST": "unix:///var/run/docker.sock"}

    def docker(*args, timeout=45, progress=False):
        result = subprocess.run(["docker", *args], cwd=tmp_path, env=env,
                                capture_output=True, text=True, timeout=timeout)
        assert not result.returncode, result.stdout[-900:] + result.stderr[-1500:]
        return result.stdout + "\n" + result.stderr if progress else result.stdout

    start = time.monotonic()
    fixture.test_independent_disposable_restore(tmp_path / "recovery", capsys)
    log(phase="fixture_restore", elapsed=round(time.monotonic() - start, 3),
        revision=PIN, verified_inputs=fixture.INPUTS)

    # Copy only tracked build inputs from the exact passing smoke tree.
    pristine = tmp_path / "pristine"
    fixture.copy_pinned_inputs(pristine)
    initial_repo, initial_state = fixture.make_fixture(tmp_path / "original")
    inventory = {}
    original_hash = fixture.archive.sha256(initial_repo / "agent_tracker" / fixture.TRACKER)

    def variant(case, *, ordered, edit):
        root = tmp_path / case
        context = shutil.copytree(pristine, root / "context")
        if ordered:
            reorder(context)
        if edit:
            path = context / APP_FILE
            path.write_bytes(path.read_bytes() + MARKER)
        sha = fixture.archive.sha256(context / APP_FILE)
        revision = PIN if case == "baseline" else f"qa-only-{case}-{sha[:12]}"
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
        cleanup.callback(compose, "down", "--timeout", "5", "--rmi", "local", timeout=60)
        start = time.monotonic()
        trace = compose("--progress", "plain", "build", "web", "worker", timeout=330, progress=True)
        build = round(time.monotonic() - start, 3)
        verify_start = time.monotonic()
        ids = {}
        dockerfiles = {}
        for role in ROLES:
            dockerfiles[role] = fixture.archive.sha256(context / payload["services"][role]["build"]["dockerfile"])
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
        log(phase="build", case=case, revision=revision, app_sha256=sha, dependency_fingerprint=digest,
            image_ids=ids, elapsed=build, inventory_seconds=round(time.monotonic() - verify_start, 3),
            dockerfiles=dockerfiles, **build_evidence(trace))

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
                assert fixture.archive.sha256(target / "agent_tracker" / fixture.TRACKER) == original_hash
            log(phase="start_and_smoke", case=case, mode=mode, elapsed=round(time.monotonic() - start, 3),
                image_ids=ids, status="verified")
            compose("down", "--timeout", "5")

        boot("post_build")
        return boot

    with ExitStack() as cleanup:
        baseline = variant("baseline", ordered=False, edit=False)
        baseline("preloaded")
        variant("baseline_edit", ordered=False, edit=True)
        variant("ordered_seed", ordered=True, edit=False)
        variant("ordered_edit", ordered=True, edit=True)
        baseline("rollback")
    log(phase="complete", isolated_projects_removed=True)
