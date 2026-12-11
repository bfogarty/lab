import pytest

from lab.libs.oke import (
    ClusterState,
    Node,
    NodePool,
    ReplaceNode,
    Target,
    UpdateNodePool,
    UpgradeControlPlane,
    UpgradeError,
    Version,
    WaitForNodePool,
    next_control_plane_version,
    plan,
)

OLD_IMAGE = "ocid1.image.oc1..old"
NEW_IMAGE = "ocid1.image.oc1..new"


def v(value: str) -> Version:
    return Version.parse(value)


def node(
    name: str, version: str, image_id: str = OLD_IMAGE, state: str = "ACTIVE"
) -> Node:
    return Node(
        id=f"ocid1.instance.oc1..{name}",
        name=name,
        state=state,
        version=v(version),
        image_id=image_id,
    )


def pool(
    version: str, *nodes: Node, image_id: str = OLD_IMAGE, size: int | None = None
) -> NodePool:
    return NodePool(
        id="ocid1.nodepool.oc1..pool",
        name="pool",
        version=v(version),
        image_id=image_id,
        boot_volume_size_gbs=50,
        size=len(nodes) if size is None else size,
        nodes=nodes,
    )


def state(version: str, available: list[str], *pools: NodePool) -> ClusterState:
    return ClusterState(
        version=v(version),
        available_upgrades=tuple(v(a) for a in available),
        node_pools=pools,
    )


TARGET = Target(control_plane=v("v1.36.4"), workers=v("v1.36.4"), image_id=NEW_IMAGE)


class TestVersion:
    def test_round_trips(self) -> None:
        assert "v1.36.4" == str(v("v1.36.4"))

    def test_orders_numerically(self) -> None:
        assert v("v1.9.0") < v("v1.10.0")

    def test_rejects_garbage(self) -> None:
        with pytest.raises(UpgradeError):
            v("latest")


class TestNextControlPlaneVersion:
    def test_goes_straight_to_a_target_one_minor_away(self) -> None:
        assert v("v1.36.4") == next_control_plane_version(
            v("v1.35.2"), v("v1.36.4"), (v("v1.36.1"), v("v1.36.4"))
        )

    def test_goes_straight_to_a_patch_upgrade(self) -> None:
        assert v("v1.36.4") == next_control_plane_version(
            v("v1.36.1"), v("v1.36.4"), (v("v1.36.4"),)
        )

    def test_steps_to_the_newest_patch_of_the_next_minor(self) -> None:
        assert v("v1.34.10") == next_control_plane_version(
            v("v1.33.10"),
            v("v1.36.4"),
            (v("v1.34.1"), v("v1.34.10"), v("v1.34.2")),
        )

    def test_fails_when_the_target_is_not_offered(self) -> None:
        with pytest.raises(UpgradeError, match="not an available upgrade"):
            next_control_plane_version(v("v1.36.1"), v("v1.36.4"), (v("v1.36.2"),))

    def test_fails_when_no_next_minor_is_offered(self) -> None:
        with pytest.raises(UpgradeError, match="no v1.34 upgrade"):
            next_control_plane_version(v("v1.33.10"), v("v1.36.4"), ())


class TestPlan:
    def test_nothing_to_do_when_up_to_date(self) -> None:
        up_to_date = state(
            "v1.36.4",
            [],
            pool("v1.36.4", node("a", "v1.36.4", NEW_IMAGE), image_id=NEW_IMAGE),
        )
        assert [] == plan(up_to_date, TARGET)

    def test_upgrades_the_control_plane_before_the_workers(self) -> None:
        p = pool("v1.36.1", node("a", "v1.36.1"))
        actions = plan(state("v1.36.1", ["v1.36.4"], p), TARGET)

        assert [
            UpgradeControlPlane(v("v1.36.4")),
            UpdateNodePool(p, v("v1.36.4"), NEW_IMAGE),
            ReplaceNode(p, p.nodes[0]),
        ] == actions

    def test_replaces_only_outdated_nodes(self) -> None:
        current = node("a", "v1.36.4", NEW_IMAGE)
        old_version = node("b", "v1.36.1", NEW_IMAGE)
        old_image = node("c", "v1.36.4", OLD_IMAGE)
        p = pool("v1.36.4", current, old_version, old_image, image_id=NEW_IMAGE)

        assert [ReplaceNode(p, old_version), ReplaceNode(p, old_image)] == plan(
            state("v1.36.4", [], p), TARGET
        )

    def test_updates_the_pool_when_only_the_image_changed(self) -> None:
        p = pool("v1.36.4", node("a", "v1.36.4", OLD_IMAGE))

        assert (
            UpdateNodePool(p, v("v1.36.4"), NEW_IMAGE)
            == plan(state("v1.36.4", [], p), TARGET)[0]
        )

    @pytest.mark.parametrize(
        "p",
        [
            pool("v1.36.4", node("a", "v1.36.4", NEW_IMAGE, state="CREATING")),
            # a replacement that hasn't been listed yet
            pool("v1.36.4", node("a", "v1.36.4", NEW_IMAGE), size=2),
        ],
    )
    def test_waits_for_an_unsettled_pool(self, p: NodePool) -> None:
        assert [WaitForNodePool(p)] == plan(state("v1.36.1", ["v1.36.4"], p), TARGET)

    def test_refuses_to_leave_workers_too_far_behind(self) -> None:
        p = pool("v1.30.10", node("a", "v1.30.10"))

        assert (
            UpgradeControlPlane(v("v1.33.10"))
            == plan(state("v1.32.10", ["v1.33.10"], p), TARGET)[0]
        )
        with pytest.raises(UpgradeError, match="upgrade in stages"):
            plan(state("v1.33.10", ["v1.34.10"], p), TARGET)

    def test_refuses_to_downgrade(self) -> None:
        with pytest.raises(UpgradeError, match="cannot downgrade"):
            plan(state("v1.37.1", [], pool("v1.36.4")), TARGET)

    def test_refuses_workers_newer_than_the_control_plane(self) -> None:
        target = Target(
            control_plane=v("v1.35.2"), workers=v("v1.36.4"), image_id=NEW_IMAGE
        )
        with pytest.raises(UpgradeError, match="cannot be newer"):
            plan(state("v1.35.2", [], pool("v1.35.2")), target)
