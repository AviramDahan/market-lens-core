"""Standalone release proof for the corrected worker build. No production configuration, network or portfolio."""
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import yaml
from openpyxl import Workbook, load_workbook

from deploy.hetzner import host_archive as archive


REVISION = "0f8ff2ae229d60134379407957eae2be758e49a5"
TRACKER = "market_lens_agent_portfolio_budget_100k.xlsx"
ROOT = Path(__file__).resolve().parents[1]
# Only this test changed after the build pin. Source QA uses a shallow PR checkout, so
# compare the actual Git tree/blob IDs rather than assuming a parent is present.
INPUTS = {
    "agent": "df461e2ad56a04786f2ea0d8aa46db550fa85463",
    "app": "940c615eb1b50086150daffa430970ab4f99bc2a",
    "deploy/hetzner": "e80a34a6e777807345ae9f2d25dacdd1c10c2a76",
    "config.yaml": "b447c0b017718ebe0af96555d0268dbdc6b1f63e",
    "pyproject.toml": "0d8a0df9a649e7b524621fd2d4aac922d236c629",
}


def make_fixture(root):
    repo, state = root / "repo", root / "runtime"
    tracker = repo / "agent_tracker" / TRACKER
    results = repo / "agent_results"
    for directory in (tracker.parent, results, state / "monitor", state / "outbox"):
        directory.mkdir(parents=True)
    wb = Workbook()
    wb.active.title = "Open Positions"
    wb.active.append(["ticker", "entry", "cost", "price", "remaining"])
    wb.active.append(["QA_ONLY", "2026-09-04T14:00:00Z", 100, 110, 1])
    ledger = wb.create_sheet("Trade Log")
    ledger.append(["ticker", "action", "quantity", "cash_out", "cash_in"])
    ledger.append(["QA_ONLY", "BUY_SIMULATED", 2, 200, 0])
    ledger.append(["QA_ONLY", "TAKE_PARTIAL_PROFIT", 1, 0, 110])
    wb.save(tracker)
    wb.close()
    (results / "dashboard_snapshot.json").write_text('{"status":"ok","cash":910,"exposure":110}')
    (results / "telegram_notifications.jsonl").write_text(
        '{"key":"qa-previous","sent_at":"2026-09-04T14:00:00Z"}\n')
    (state / "deployed_revision").write_text(REVISION)
    (state / "monitor/latest_status.json").write_text(
        '{"schema_version":1,"run_id":"monitor_fixture","status":"MONITOR_OK","event_count":1}')
    (state / "outbox/monitor.json").write_text(json.dumps({
        "schema_version": 1, "run_id": "fixture", "events": [{"position": {"quantity": 2}, "event": {
            "ticker": "QA_ONLY", "action": "TAKE_PARTIAL_PROFIT", "quantity": 1,
            "triggered_at": "2026-09-04T14:13:00Z", "trigger_price": 110,
            "high": 111, "low": 108, "close": 109, "cash_in": 110, "note": "synthetic",
        }}],
    }))
    return repo, state


def test_independent_disposable_restore(tmp_path, capsys):
    repo, state = make_fixture(tmp_path / "source")
    original = {name: archive.sha256(path) for name, path in archive.recovery_files(repo, state).items()}
    spool, restored = tmp_path / "spool", tmp_path / "restored"
    # Exclusive fixture, no runtime writer. Always restore to a different directory.
    bundle = archive.freeze(repo, state, spool, source_revision=REVISION)
    manifest = json.loads((bundle / "manifest.json").read_text())

    def fetch(generation, name, destination):
        assert generation == bundle.name and name == Path(name).name
        shutil.copyfile(bundle / name, destination)

    proof = archive.restore(manifest, restored, fetch)
    assert proof["all_hashes_verified"] and proof["workbook_verified"]
    assert proof["generation"] == bundle.name
    assert (restored / "runtime/deployed_revision").read_text() == REVISION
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


def test_worker_origin_is_private_and_matches_smoke():
    from deploy.hetzner.smoke_worker import HEALTH_URL

    services = yaml.safe_load((ROOT / "deploy/hetzner/compose.runtime.yaml").read_text())["services"]
    networks = services["web"]["networks"]
    worker = services["worker"]
    alias = "market-lens-web.internal"
    assert networks["default"]["aliases"] == [alias]
    assert alias not in networks["ingress"]["aliases"]
    assert set(worker.get("networks", ["default"])) == {"default"}
    origin = worker["environment"]["MARKET_LENS_URL"]
    assert origin == f"http://{alias}:8000/"
    assert HEALTH_URL == origin + "health"
    assert worker["environment"]["MARKET_LENS_PUBLIC_URL"].startswith("https://")


def isolated_compose(context, repo, state, private, database):
    # Reuse only the pinned image definitions, resource limits and read-only
    # settings. Do not inherit live env files, host mounts, ports or ingress.
    source = yaml.safe_load((context / "deploy/hetzner/compose.runtime.yaml").read_text())
    services = {}
    for role in ("web", "worker"):
        template = source["services"][role]
        config = {k: template[k] for k in ("tmpfs", "security_opt", "read_only",
                  "mem_limit", "cpus", "pids_limit", "shm_size") if k in template}
        config["build"] = {"context": str(context), "dockerfile": template["build"]["dockerfile"],
                           "args": {"SOURCE_REVISION": REVISION}}
        config["networks"] = ["fixture"]
        config["restart"] = "no"
        config["environment"] = {
            "MARKET_LENS_HETZNER_WRITER_ENABLED": "false",
            "MARKET_LENS_ISOLATE_MONITOR": "false",
            "MARKET_LENS_RENDER_SHADOW_MONITOR_ENABLED": "false",
            "MARKET_LENS_DASHBOARD_SNAPSHOT_SYNC_ENABLED": "false",
            "MARKET_LENS_RESULTS_SYNC_ENABLED": "false",
            "MARKET_LENS_DASHBOARD_ASSET_SYNC_ENABLED": "false",
            "MPLCONFIGDIR": "/tmp/matplotlib", "XDG_CACHE_HOME": "/tmp/.cache",
        }
        services[role] = config
    # Only the exact private origin is copied, never the ingress or public configuration.
    aliases = source["services"]["web"]["networks"]["default"]["aliases"]
    origin = source["services"]["worker"]["environment"]["MARKET_LENS_URL"]
    assert aliases == ["market-lens-web.internal"] and origin == "http://market-lens-web.internal:8000/"
    services["web"]["networks"] = {"fixture": {"aliases": aliases}}
    services["worker"]["environment"]["MARKET_LENS_URL"] = origin
    services["web"]["environment"].update(
        MARKET_LENS_DB_PATH="/app/data/setups.sqlite", MARKET_LENS_AUTH_MODE="open", PORT="8000")
    services["web"]["volumes"] = [
        f"{repo}/agent_tracker:/app/agent_tracker:ro", f"{repo}/agent_results:/app/agent_results:ro",
        f"{state}:/app/runtime:ro", f"{database}:/app/data:rw",
    ]
    services["worker"]["volumes"] = [
        f"{private}/agent_tracker:/app/agent_tracker:rw", f"{private}/agent_results:/app/agent_results:rw",
        f"{private}/runtime:/app/runtime:rw", f"{repo}/agent_results:/app/agent_results_history:ro",
    ]
    return {"services": services, "networks": {"fixture": {"internal": True}}}


# Test-only trace, separate from the unmodified smoke command. Keep the same
# default browser, context and literal internal URL. Never dump request URLs,
# proxy/environment values, cookies, full browser switches or response bodies.
HEALTH_TRACE = r"""
import json
import os
import urllib.request
from importlib.metadata import version
from urllib.parse import urlsplit
from playwright.sync_api import Error, sync_playwright

target = os.environ["MARKET_LENS_URL"] + "health"
assert target == "http://market-lens-web.internal:8000/health"


def endpoint(url):
    parts = urlsplit(url)
    if (parts.hostname, parts.port, parts.path) == ("market-lens-web.internal", 8000, "/health"):
        return parts.scheme + "://market-lens-web.internal:8000/health"
    return "other"


def report(label, **values):
    print("Health trace " + label + ": " + json.dumps(values, sort_keys=True), flush=True)


def selected(headers):
    keep = {"strict-transport-security", "non-authoritative-reason", "content-type",
            "upgrade-insecure-requests", "location", "content-security-policy", "server"}
    return {key.lower(): endpoint(value) if key.lower() == "location" else str(value)[:100]
            for key, value in headers.items() if key.lower() in keep}


def response(label, entry):
    report(label, url=endpoint(entry["url"]), status=entry["status"],
           protocol=entry.get("protocol"), headers=selected(entry.get("headers", {})))


def request(entry):
    if entry.get("type") != "Document":
        return
    if "redirectResponse" in entry:
        response("redirect", entry["redirectResponse"])
    item = entry["request"]
    report("request", url=endpoint(item["url"]), headers=selected(item["headers"]),
           method=item["method"], initiator=entry["initiator"]["type"])


with urllib.request.urlopen(target, timeout=5) as result:
    report("python", url=endpoint(result.geturl()), status=result.status,
           headers=selected(result.headers), revision=json.load(result).get("revision"))
    assert result.status == 200 and result.geturl() == target

with sync_playwright() as pw:
    browser = pw.chromium.launch(headless=True)
    try:
        page = browser.new_page()
        session = page.context.new_cdp_session(page)
        info = session.send("Browser.getVersion")
        report("browser", product=info["product"], protocol=info["protocolVersion"],
               engine=pw.chromium.name, playwright=version("playwright"),
               contexts=len(browser.contexts), pages=len(page.context.pages),
               proxy_present=any(os.getenv(key) for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                                                            "http_proxy", "https_proxy", "all_proxy")))
        session.on("Network.requestWillBeSent", request)
        session.on("Network.responseReceived", lambda event: response("response", event["response"])
                   if event.get("type") == "Document" else None)
        session.on("Network.loadingFailed", lambda event: report("failed", reason=event["errorText"])
                   if event.get("type") == "Document" else None)
        session.send("Network.enable")
        try:
            result = page.goto(target, timeout=15000)
            report("navigation", url=endpoint(page.url), status=result.status if result else None)
            assert result is not None and result.status == 200 and page.url == target
        except Error as exc:
            report("navigation", url=endpoint(page.url), error=type(exc).__name__)
            raise
    finally:
        browser.close()
"""


def test_pinned_web_and_chromium_worker(tmp_path, capsys):
    if (os.getenv("GITHUB_ACTIONS") != "true" or os.getenv("GITHUB_EVENT_NAME") != "pull_request"
            or os.getenv("GITHUB_BASE_REF") != "dot/worker-libatomic-20261213"
            or os.getenv("GITHUB_HEAD_REF") != "dot/worker-private-origin-20261213"):
        pytest.skip("Only the designated validation PR runs the container smoke")
    assert os.environ["GITHUB_REPOSITORY"] == "AviramDahan/market-lens-core"
    assert os.environ["RUNNER_ENVIRONMENT"] == "github-hosted" and sys.platform == "linux"
    assert os.environ["GITHUB_JOB"] == "source-qa"
    assert Path("/var/run/docker.sock").is_socket()
    context, private, database = (tmp_path / name for name in ("source", "private", "database"))
    copy_pinned_inputs(context)
    repo, state = make_fixture(tmp_path / "fixture")
    database.mkdir()
    shutil.copytree(repo / "agent_tracker", private / "agent_tracker")
    (private / "agent_results").mkdir()
    (private / "runtime").mkdir()
    digest = archive.sha256(repo / "agent_tracker" / TRACKER)
    project = "mlqa" + uuid.uuid4().hex[:12]
    config = tmp_path / "compose.json"
    config.write_text(json.dumps(isolated_compose(context, repo, state, private, database)))
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"],
           "DOCKER_CONFIG": str(tmp_path / "empty-config"),
           "DOCKER_HOST": "unix:///var/run/docker.sock"}

    def docker(*args, timeout=40):
        result = subprocess.run(["docker", *args], cwd=tmp_path, env=env,
                                capture_output=True, text=True, timeout=timeout)
        assert result.returncode == 0, result.stdout[-1500:] + result.stderr[-3000:]
        return result.stdout

    def compose(*args, **kwargs):
        return docker("compose", "-p", project, "-f", str(config), *args, **kwargs)

    rendered = json.loads(compose("config", "--format", "json"))
    assert set(rendered["services"]) == {"web", "worker"}
    assert set(rendered["networks"]) == {"fixture"} and rendered["networks"]["fixture"]["internal"]
    for service in rendered["services"].values():
        assert not service.get("ports") and set(service["networks"]) == {"fixture"}
        assert service["read_only"] and not service.get("env_file")
        for mount in service["volumes"]:
            assert mount["type"] == "bind" and Path(mount["source"]).resolve().is_relative_to(tmp_path)
    try:
        # Only builds use registry access. Both runtime services are confined
        # to this unique project-internal network with no published ports.
        with capsys.disabled():
            print(f"\nBuilding isolated web + worker from verified inputs at {REVISION}", flush=True)
        compose("build", "web", "worker", timeout=420)
        compose("up", "-d", "--no-build", "--pull", "never", "web")
        network = rendered["networks"]["fixture"]["name"]
        assert json.loads(docker("network", "inspect", network))[0]["Internal"] is True
        web = json.loads(docker("inspect", compose("ps", "-q", "web").strip()))[0]
        assert set(web["NetworkSettings"]["Networks"]) == {network}
        assert not web["HostConfig"]["PortBindings"]
        assert web["Config"]["Labels"]["org.opencontainers.image.revision"] == REVISION
        try:
            output = compose("run", "--rm", "--no-deps", "--pull", "never", "worker",
                             "python", "deploy/hetzner/smoke_worker.py", timeout=100)
        finally:
            trace = compose("run", "--rm", "--no-deps", "--pull", "never", "worker",
                            "python", "-c", HEALTH_TRACE, timeout=55)
            with capsys.disabled():
                print(trace, flush=True)
            assert REVISION in trace and "Health trace redirect:" not in trace
        assert "Runtime worker Chromium and web connectivity OK" in output
        body = compose("exec", "-T", "web", "python", "-c",
                       "import urllib.request; print(urllib.request.urlopen("
                       "'http://127.0.0.1:8000/health', timeout=5).read().decode())")
        assert json.loads(body) == {"status": "ok", "revision": REVISION}
        assert archive.sha256(private / "agent_tracker" / TRACKER) == digest
        assert archive.sha256(repo / "agent_tracker" / TRACKER) == digest
    finally:
        compose("down", "--timeout", "5", "--rmi", "local", timeout=45)
    with capsys.disabled():
        print(f"\nCompose smoke passed: worker Chromium /health 200; web revision {REVISION}; "
              "one internal network, no published ports, unchanged fixture hashes, teardown complete")
