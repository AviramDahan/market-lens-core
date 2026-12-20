from types import SimpleNamespace

import pytest

from deploy.hetzner import rollback_preflight as preflight


PREVIOUS, NEW = "a" * 40, "b" * 40
IDS = {role: "sha256:" + str(i) * 64 for i, role in enumerate(preflight.ROLES, 1)}
METADATA = {image: (image, PREVIOUS if role.startswith("previous") else NEW)
            for role, image in IDS.items()}


def test_exact_pairs():
    preflight.verify_pairs(IDS, PREVIOUS, NEW, METADATA.__getitem__)


@pytest.mark.parametrize("mutation", ["tag", "duplicate", "other_id", "wrong_revision"])
def test_pair_guard(mutation):
    ids, metadata = IDS.copy(), METADATA.copy()
    candidate = ids["candidate_worker"]
    if mutation == "tag":
        ids["candidate_worker"] = "worker:latest"
    elif mutation == "duplicate":
        ids["candidate_worker"] = ids["previous_worker"]
    elif mutation == "other_id":
        metadata[candidate] = (ids["candidate_web"], NEW)
    else:
        metadata[candidate] = (candidate, PREVIOUS)
    with pytest.raises(ValueError):
        preflight.verify_pairs(ids, PREVIOUS, NEW, metadata.__getitem__)


def test_shared_volume_uses_combined_budgets(monkeypatch):
    gib = preflight.GIB
    disk = SimpleNamespace(stat=lambda: SimpleNamespace(st_dev=1))
    monkeypatch.setattr(preflight.shutil, "disk_usage", lambda _: SimpleNamespace(free=15 * gib))
    preflight.verify_capacity(disk, disk, 2 * gib, gib)
    with pytest.raises(ValueError, match="additional bytes required: 1$"):
        preflight.verify_capacity(disk, disk, 2 * gib, gib + 1)


def test_separate_disk_does_not_borrow_from_other_disk(monkeypatch):
    gib = preflight.GIB
    docker = SimpleNamespace(stat=lambda: SimpleNamespace(st_dev=1))
    scratch = SimpleNamespace(stat=lambda: SimpleNamespace(st_dev=2))
    monkeypatch.setattr(preflight.shutil, "disk_usage",
                        lambda p: SimpleNamespace(free=(13 if p is docker else 30) * gib))
    preflight.verify_capacity(docker, scratch, gib, 3 * gib)
    with pytest.raises(ValueError, match="Disk reserve"):
        preflight.verify_capacity(docker, scratch, gib + 1, 3 * gib)
