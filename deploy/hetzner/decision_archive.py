"""Retire only independently restored decisions or scan diagnostics."""
import argparse
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tarfile
import tempfile

from . import cold_backups as cold
from .github_archive import GitHubArchive
from .notify_ops import env_value

ROOT = Path("/home/trader/market-lens-runtime")
STATE = Path("/home/trader/market-lens-runtime-state")
FORMATS = {
    "decisions": ("market_lens_agent_*.jsonl", re.compile(r"market_lens_agent_(\d{8})_\d{6}\.jsonl")),
    "diagnostics": ("diagnostics_*.json", re.compile(r"diagnostics_(\d{8})_\d{6}\.json")),
}
MAX_BATCH = 512 * 1024**2


def eligible_files(directory, *, now):
    cutoff = now.date() - timedelta(days=30)
    pattern, valid = FORMATS[directory.name]
    for path in sorted(directory.glob(pattern)):
        match = valid.fullmatch(path.name)
        if not match or match[1] >= cutoff.strftime("%Y%m%d") or path.is_symlink() or not path.is_file():
            continue
        stat = path.stat()
        if datetime.fromtimestamp(stat.st_mtime, timezone.utc) > now - timedelta(days=7):
            continue
        cold.safe_file(directory, path)
        yield path, stat.st_size


def choose(directory, *, now, byte_limit=MAX_BATCH):
    paths = []
    size = 0
    for path, file_size in eligible_files(directory, now=now):
        if size + file_size > byte_limit:
            continue  # oversized older files must not starve subsequent smaller ones
        paths.append(path)
        size += file_size
    return paths


def estimate(directory, work_parent, *, now, byte_limit=MAX_BATCH):
    """Inventory only: no payload reads, archive creation, upload or retirement."""
    files = list(eligible_files(directory, now=now))
    disk_path = work_parent
    while not disk_path.exists() and disk_path != disk_path.parent:
        disk_path = disk_path.parent
    free = shutil.disk_usage(disk_path).free
    reserve = 12 * 1024**3
    selected = set(choose(directory, now=now, byte_limit=byte_limit))
    return {"mode": "read_only_inventory_not_archive_verification",
            "eligible_files": len(files), "eligible_original_bytes": sum(size for _, size in files),
            "selected_files": len(selected),
            "selected_original_bytes": sum(size for path, size in files if path in selected),
            "oversized_files": sum(size > byte_limit for _, size in files),
            "batch_limit_bytes": byte_limit, "free_bytes": free,
            "required_free_bytes": reserve + 2 * byte_limit,
            "prepare_headroom_ok": free >= reserve + 2 * byte_limit,
            "maximum_batch_mib_by_headroom": min(MAX_BATCH, max(0, (free-reserve)//2)) // 1024**2}


def raw_hash(stream):
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(256 * 1024), b""):
        digest.update(block)
    return digest.hexdigest()


def prepare(directory, work, store, *, now, byte_limit=MAX_BATCH):
    paths = choose(directory, now=now, byte_limit=byte_limit)
    if not paths:
        return None
    if shutil.disk_usage(work.parent).free < 12 * 1024**3 + 2 * byte_limit:
        raise RuntimeError("Insufficient free space for verified archive")
    work.mkdir(mode=0o700)
    manifest = {}
    bundle = work / "decision-history.tar"
    prefix = f"agent_results/{directory.name}/"
    with tarfile.open(bundle, "x") as archive:
        for source in paths:
            cold.safe_file(directory, source)
            frozen = cold.signature(source)
            with tempfile.TemporaryDirectory(dir=work) as tmp:
                packed = Path(tmp) / (source.name + ".gz")
                with source.open("rb") as raw, packed.open("wb") as target:
                    with gzip.GzipFile(fileobj=target, mode="wb", filename="", mtime=0, compresslevel=4) as zipped:
                        previous = b""
                        for block in iter(lambda: raw.read(256 * 1024), b""):
                            if cold.SECRET.search(previous + block):
                                raise ValueError("Sensitive text was found; preserve original in place")
                            zipped.write(block)
                            previous = block[-512:]
                with gzip.open(packed, "rb") as restored:
                    digest = raw_hash(restored)
                if cold.signature(source) != frozen or cold.sha256(source) != digest:
                    raise ValueError("Source changed while preparing archive")
                manifest[source.name] = {"sha256": digest, "bytes": frozen[0], "gzip_sha256": cold.sha256(packed)}
                archive.add(packed, arcname=prefix + packed.name, recursive=False)
        cold.atomic_json(work / "manifest.json", manifest)
        archive.add(work / "manifest.json", arcname=prefix + "manifest.json", recursive=False)
    receipt = cold.offload_file(work, bundle, store, now=now)
    return {"files": len(manifest), "bytes": sum(row["bytes"] for row in manifest.values()),
            "release_tag": receipt["release_tag"]}


def verify_restore(work, store, kind="decisions"):
    _, valid = FORMATS[kind]
    prefix = f"agent_results/{kind}/"
    manifest = json.loads((work / "manifest.json").read_text())
    receipt = json.loads((work / "decision-history.tar.archive.json").read_text())
    restored = work / "restored.tar"
    if not restored.exists():
        cold.restore_receipt(receipt, restored, store)
    if cold.sha256(restored) != receipt["sha256"]:
        raise ValueError("Restored archive differs from the private receipt")
    with tarfile.open(restored, "r:") as archive:
        if json.load(archive.extractfile(prefix + "manifest.json")) != manifest:
            raise ValueError("Restored manifest differs")
        for name, row in manifest.items():
            if not valid.fullmatch(name):
                raise ValueError("Invalid result file")
            entry = prefix + name + ".gz"
            with archive.extractfile(entry) as packed:
                if raw_hash(packed) != row["gzip_sha256"]:
                    raise ValueError("Compressed decision changed")
            with archive.extractfile(entry) as packed, gzip.GzipFile(fileobj=packed) as raw:
                if raw_hash(raw) != row["sha256"]:
                    raise ValueError("Restored decision changed")
    return manifest, restored


def retire(directory, manifest, restored):
    _, valid = FORMATS[directory.name]
    if not manifest or not all(valid.fullmatch(name) for name in manifest):
        raise ValueError("Unexpected result type")
    # Install and verify every readable sidecar before retiring any originals.
    with tarfile.open(restored, "r:") as archive:
        for name, row in manifest.items():
            source = directory / name
            packed = directory / (name + ".gz")
            if source.exists():
                cold.safe_file(directory, source)
                if cold.sha256(source) != row["sha256"]:
                    raise ValueError("Live decision changed after backup")
            if not packed.exists():
                descriptor, temporary = tempfile.mkstemp(dir=directory)
                temp = Path(temporary)
                try:
                    with os.fdopen(descriptor, "wb") as output:
                        with archive.extractfile(f"agent_results/{directory.name}/{packed.name}") as stream:
                            shutil.copyfileobj(stream, output)
                        output.flush()
                        os.fsync(output.fileno())
                    temp.chmod(0o644)
                    os.link(temp, packed)
                finally:
                    temp.unlink()
            cold.safe_file(directory, packed)
            if cold.sha256(packed) != row["gzip_sha256"]:
                raise ValueError("Live sidecar differs from archive")
    cold.sync_directory(directory)
    removed = 0
    for name, row in manifest.items():
        source = directory / name
        if source.exists():
            cold.safe_file(directory, source)
            if cold.sha256(source) != row["sha256"]:
                raise ValueError("Live decision changed before retirement")
            source.unlink()
            removed += row["bytes"]
    cold.sync_directory(directory)
    return removed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["estimate", "prepare", "verify", "retire"])
    parser.add_argument("batch", type=str)
    parser.add_argument("--kind", choices=FORMATS, default="decisions")
    parser.add_argument("--mib", type=int, default=512, choices=range(1, 513), metavar="1..512")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9-]{1,50}", args.batch):
        parser.error("Invalid batch name")
    directory = ROOT / "agent_results" / args.kind
    parent = STATE / "maintenance" / ("decision-archive" if args.kind == "decisions" else "diagnostic-archive")
    if args.action == "estimate":
        print(json.dumps(estimate(directory, parent, now=datetime.now(timezone.utc),
                                  byte_limit=args.mib * 1024**2), sort_keys=True))
        return
    parent.mkdir(exist_ok=True, parents=True, mode=0o700)
    work = parent / args.batch
    store = GitHubArchive(env_value("MARKET_LENS_ARCHIVE_REPOSITORY"), env_value("MARKET_LENS_ARCHIVE_TOKEN"))
    if args.action == "prepare":
        print(prepare(directory, work, store, now=datetime.now(timezone.utc), byte_limit=args.mib * 1024**2))
        return
    manifest, restored = verify_restore(work, store, args.kind)
    if args.action == "verify":
        print({"restored_verified": len(manifest)})
        return
    import subprocess
    from .run_runtime import writer_lock
    # A staged scan can hold historical file identities outside the writer lock.
    for unit in ("market-lens-scanner.timer", "market-lens-scanner.service"):
        status = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, timeout=10)
        if status.stdout.strip() != "inactive":
            raise RuntimeError("Drain and pause scanner before replacing historical results")
    with writer_lock():
        if any((STATE / "checkpoints" / name).exists() for name in ("pending.json", "local_write.json")):
            raise RuntimeError("Portfolio transaction pending")
        removed = retire(directory, manifest, restored)
        print({"restored_verified": len(manifest), "retired_bytes": removed,
               "compressed_bytes": sum((directory / (name + ".gz")).stat().st_size for name in manifest)})
        # Verified bundle still exists remotely and identical sidecars now serve HTTP.
        restored.unlink()


if __name__ == "__main__":
    main()
