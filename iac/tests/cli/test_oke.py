import json
from typing import Any

import pytest
import typer

from lab.cli import oke as oke_module
from lab.cli.oke import upgrade
from lab.libs.oke import Target, Version

CLUSTER_ID = "ocid1.cluster.oc1..cluster"
POOL_ID = "ocid1.nodepool.oc1..pool"
OLD_IMAGE = "ocid1.image.oc1..old"
NEW_IMAGE = "ocid1.image.oc1..new"

TARGET = Target(
    control_plane=Version.parse("v1.36.4"),
    workers=Version.parse("v1.36.4"),
    image_id=NEW_IMAGE,
)

MUTATIONS = {"update", "delete-node"}


class FakeOke:
    """
    Just enough of the OKE API, as seen through the `oci` CLI, to run an
    upgrade: the control plane offers the next minor's newest patch, and a
    deleted node is replaced from the pool's current version and image.
    """

    OFFERED = ["v1.34.10", "v1.35.2", "v1.36.1", "v1.36.4"]

    def __init__(self, version: str, workers: str) -> None:
        self.version = version
        self.pool_version = workers
        self.pool_image = OLD_IMAGE
        self.nodes = {
            f"ocid1.instance.oc1..{i}": (workers, OLD_IMAGE) for i in range(2)
        }
        self.replacements = 0
        self.calls: list[tuple[str, ...]] = []

    def available(self) -> list[str]:
        current = Version.parse(self.version)
        return [
            o
            for o in self.OFFERED
            if Version.parse(o) > current
            and Version.parse(o).minor <= current.minor + 1
        ]

    def __call__(self, *args: str) -> Any:
        self.calls.append(args)
        opts = dict(zip(args[3::2], args[4::2]))
        match args[:3]:
            case ("ce", "cluster", "get"):
                return {
                    "compartment-id": "ocid1.compartment.oc1..c",
                    "kubernetes-version": self.version,
                    "available-kubernetes-upgrades": self.available(),
                }
            case ("ce", "node-pool", "list"):
                return [{"id": POOL_ID}]
            case ("ce", "node-pool", "get"):
                return {
                    "id": POOL_ID,
                    "name": "default",
                    "kubernetes-version": self.pool_version,
                    "node-source-details": {
                        "image-id": self.pool_image,
                        "boot-volume-size-in-gbs": 50,
                    },
                    "node-config-details": {"size": 2},
                    "nodes": [
                        {
                            "id": node_id,
                            "name": node_id.rsplit(".", 1)[-1],
                            "lifecycle-state": "ACTIVE",
                            "kubernetes-version": version,
                        }
                        for node_id, (version, _) in self.nodes.items()
                    ],
                }
            case ("compute", "instance", "get"):
                _, image = self.nodes[opts["--instance-id"]]
                return {"source-details": {"image-id": image}}
            case ("ce", "cluster", "update"):
                assert opts["--kubernetes-version"] in self.available()
                self.version = opts["--kubernetes-version"]
            case ("ce", "node-pool", "update"):
                self.pool_version = opts["--kubernetes-version"]
                details = json.loads(opts["--node-source-details"])
                assert 50 == details["bootVolumeSizeInGBs"]
                self.pool_image = details["imageId"]
            case ("ce", "node-pool", "delete-node"):
                assert "false" == opts["--is-decrement-size"]
                del self.nodes[opts["--node-id"]]
                self.replacements += 1
                self.nodes[f"ocid1.instance.oc1..new{self.replacements}"] = (
                    self.pool_version,
                    self.pool_image,
                )
            case _:
                raise AssertionError(f"unexpected oci call: {args}")
        return {"id": "ocid1.workrequest.oc1..wr", "status": "SUCCEEDED"}

    @property
    def mutations(self) -> list[tuple[str, ...]]:
        return [c for c in self.calls if c[2] in MUTATIONS]


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(oke_module.shutil, "which", lambda tool: f"/bin/{tool}")
    monkeypatch.setattr(oke_module.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(oke_module, "read_target", lambda: TARGET)


def use(monkeypatch: pytest.MonkeyPatch, fake: FakeOke) -> FakeOke:
    monkeypatch.setattr(oke_module, "oci", fake)
    return fake


class TestUpgrade:
    def test_dry_run_changes_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = use(monkeypatch, FakeOke("v1.36.1", "v1.36.1"))

        upgrade(cluster_id=CLUSTER_ID, execute=False)

        assert [] == fake.mutations

    def test_steps_the_control_plane_then_replaces_each_node(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = use(monkeypatch, FakeOke("v1.33.10", "v1.33.10"))

        upgrade(cluster_id=CLUSTER_ID, execute=True)

        assert ["v1.34.10", "v1.35.2", "v1.36.4"] == [
            dict(zip(c[3::2], c[4::2]))["--kubernetes-version"]
            for c in fake.mutations
            if c[:3] == ("ce", "cluster", "update")
        ]
        assert 2 == fake.replacements
        assert {("v1.36.4", NEW_IMAGE)} == set(fake.nodes.values())

    def test_is_a_no_op_when_up_to_date(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeOke("v1.36.4", "v1.36.4")
        fake.pool_image = NEW_IMAGE
        fake.nodes = {k: ("v1.36.4", NEW_IMAGE) for k in fake.nodes}
        use(monkeypatch, fake)

        upgrade(cluster_id=CLUSTER_ID, execute=True)

        assert [] == fake.mutations

    def test_stops_on_a_failed_work_request(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeOke("v1.36.1", "v1.36.1")
        failing = lambda *args: (  # noqa: E731
            {"id": "wr", "status": "FAILED"} if args[2] in MUTATIONS else fake(*args)
        )
        monkeypatch.setattr(oke_module, "oci", failing)

        with pytest.raises(typer.Exit):
            upgrade(cluster_id=CLUSTER_ID, execute=True)


def test_oke_is_a_labcli_command() -> None:
    from lab.__main__ import app

    assert "oke" in [group.name for group in app.registered_groups]
