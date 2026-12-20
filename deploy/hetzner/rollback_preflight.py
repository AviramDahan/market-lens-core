"""Read-only Docker image and disk checks. A pass never authorizes a release."""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
from pathlib import Path

GIB = 1024**3
RESERVE_BYTES = 12 * GIB
ROLES = ("previous_web", "previous_worker", "candidate_web", "candidate_worker")
DOCKER = ("docker", "--host", "unix:///var/run/docker.sock")


def verify_pairs(images, previous_revision, candidate_revision, inspect_image):
    revisions = (previous_revision, candidate_revision)
    if any(not re.fullmatch(r"[0-9a-f]{40}", rev) for rev in revisions) or revisions[0] == revisions[1]:
        raise ValueError("Require distinct full previous and candidate revisions")
    if set(images) != set(ROLES):
        raise ValueError("Require the complete previous and candidate pairs")
    if len(set(images.values())) != 4 or any(
        not re.fullmatch(r"sha256:[0-9a-f]{64}", value) for value in images.values()
    ):
        raise ValueError("Require four distinct immutable image IDs, not tags")
    for index, role in enumerate(ROLES):
        expected = images[role]
        actual_id, actual_revision = inspect_image(expected)
        if actual_id != expected or actual_revision != revisions[index // 2]:
            raise ValueError(f"Image identity or revision mismatch: {role}")


def verify_capacity(docker_root: Path, scratch: Path, image_bytes: int, scratch_bytes: int):
    if image_bytes < 0 or scratch_bytes <= 0:
        raise ValueError("Supply a nonnegative image budget and positive scratch budget in bytes")
    budgets = {}
    for path, budget in ((docker_root, image_bytes), (scratch, scratch_bytes)):
        device = path.stat().st_dev
        free = shutil.disk_usage(path).free
        prior_free, prior_budget = budgets.get(device, (free, 0))
        budgets[device] = (min(prior_free, free), prior_budget + budget)
    gaps = [max(0, RESERVE_BYTES + budget - free) for free, budget in budgets.values()]
    if any(gaps):
        raise ValueError(f"Disk reserve would be breached; additional bytes required: {sum(gaps)}")


def query(*args):
    return subprocess.check_output([*DOCKER, *args], text=True, stderr=subprocess.DEVNULL, timeout=10).strip()


def inspect_image(image):
    return query("image", "inspect", "--format",
                 '{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}}', image).split()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for role in ROLES:
        parser.add_argument("--" + role.replace("_", "-"), required=True)
    parser.add_argument("--previous-revision", required=True)
    parser.add_argument("--candidate-revision", required=True)
    parser.add_argument("--scratch", type=Path, required=True, help="Already existing private test directory")
    parser.add_argument("--image-bytes", type=int, required=True,
                        help="Conservative remaining build/load budget; zero only if both pairs are already loaded")
    parser.add_argument("--scratch-bytes", type=int, required=True)
    args = parser.parse_args()
    try:
        images = {role: getattr(args, role) for role in ROLES}
        root = Path(query("info", "--format", "{{.DockerRootDir}}"))
        if not root.is_absolute() or not args.scratch.is_dir():
            raise ValueError("Docker root and isolated scratch directory must be locally accessible")
        verify_capacity(root, args.scratch, args.image_bytes, args.scratch_bytes)
        verify_pairs(images, args.previous_revision, args.candidate_revision, inspect_image)
    except ValueError as error:
        print(json.dumps({"status": "BLOCKED", "reason": str(error)}))
        return 2
    except (OSError, subprocess.SubprocessError):
        print(json.dumps({"status": "BLOCKED", "reason": "Local Docker or storage metadata unavailable"}))
        return 2
    print(json.dumps({"status": "PREFLIGHT_PASS", "images": images,
                      "not_verified": ["isolation", "startup", "workbook", "ready", "rollback"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
