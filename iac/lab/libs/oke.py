"""
Plans an in-place upgrade of an OKE cluster to the versions pinned in code.

OKE upgrades the control plane one minor version at a time, and workers may
lag the control plane by at most three minor versions. Terraform can only set
the final version, so the control plane steps happen out-of-band. Node pools
in a basic cluster cannot cycle their nodes, so existing nodes are replaced
one at a time.

Everything here is pure: `plan` turns an observed `ClusterState` into the
actions still needed, and the caller re-reads the state after each action.
"""

import re
from dataclasses import dataclass

from lab.libs.exceptions import LabError

# how far kubelets may lag the API server, from k8s 1.28 onwards
MAX_WORKER_SKEW = 3


class UpgradeError(LabError):
    pass


@dataclass(frozen=True, order=True)
class Version:
    major: int
    minor: int
    patch: int

    @classmethod
    def parse(cls, value: str) -> "Version":
        if not (m := re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", value)):
            raise UpgradeError(f"not a kubernetes version: {value!r}")
        return cls(*(int(part) for part in m.groups()))

    def __str__(self) -> str:
        return f"v{self.major}.{self.minor}.{self.patch}"


@dataclass(frozen=True)
class Node:
    id: str
    name: str
    state: str
    version: Version
    image_id: str


@dataclass(frozen=True)
class NodePool:
    id: str
    name: str
    version: Version
    image_id: str
    boot_volume_size_gbs: int
    size: int
    nodes: tuple[Node, ...]

    @property
    def is_settled(self) -> bool:
        """Whether every node is ACTIVE and the pool is at its full size."""
        return len(self.nodes) == self.size and all(
            n.state == "ACTIVE" for n in self.nodes
        )


@dataclass(frozen=True)
class ClusterState:
    version: Version
    available_upgrades: tuple[Version, ...]
    node_pools: tuple[NodePool, ...]


@dataclass(frozen=True)
class Target:
    control_plane: Version
    workers: Version
    image_id: str


@dataclass(frozen=True)
class UpgradeControlPlane:
    to: Version

    def __str__(self) -> str:
        return f"upgrade the control plane to {self.to}"


@dataclass(frozen=True)
class UpdateNodePool:
    pool: NodePool
    version: Version
    image_id: str

    def __str__(self) -> str:
        return (
            f"set node pool {self.pool.name} to {self.version} "
            f"with image {self.image_id}"
        )


@dataclass(frozen=True)
class ReplaceNode:
    pool: NodePool
    node: Node

    def __str__(self) -> str:
        return f"replace node {self.node.name} in node pool {self.pool.name}"


@dataclass(frozen=True)
class WaitForNodePool:
    pool: NodePool

    def __str__(self) -> str:
        return f"wait for node pool {self.pool.name} to settle"


Action = UpgradeControlPlane | UpdateNodePool | ReplaceNode | WaitForNodePool


def next_control_plane_version(
    current: Version, target: Version, available: tuple[Version, ...]
) -> Version:
    """
    The next version on the way to `target`: `target` itself when it is at
    most one minor away, otherwise the newest patch of the next minor.
    """
    if target.minor - current.minor <= 1:
        if target in available:
            return target
        raise UpgradeError(
            f"{target} is not an available upgrade from {current}. "
            f"available: {', '.join(map(str, available)) or 'none'}"
        )

    next_minor = [v for v in available if v.minor == current.minor + 1]
    if not next_minor:
        raise UpgradeError(
            f"no v{current.major}.{current.minor + 1} upgrade is available "
            f"from {current}. available: {', '.join(map(str, available)) or 'none'}"
        )
    return max(next_minor)


def plan(state: ClusterState, target: Target) -> list[Action]:
    """
    The actions still needed to bring the cluster to `target`, in order.

    Only the first action is guaranteed to be valid: the control plane may
    need several steps, and each step is chosen from the upgrades OKE offers
    after the previous one.
    """
    if target.workers > target.control_plane:
        raise UpgradeError(
            f"workers ({target.workers}) cannot be newer than the control "
            f"plane ({target.control_plane})"
        )
    if state.version > target.control_plane:
        raise UpgradeError(
            f"the control plane is on {state.version}, newer than the "
            f"pinned {target.control_plane}. OKE cannot downgrade; update "
            "the pinned versions instead"
        )

    # don't start anything while a pool is still replacing or adding nodes
    unsettled = [p for p in state.node_pools if not p.is_settled]
    if unsettled:
        return [WaitForNodePool(p) for p in unsettled]

    actions: list[Action] = []

    if state.version < target.control_plane:
        step = next_control_plane_version(
            state.version, target.control_plane, state.available_upgrades
        )
        oldest_worker = min(
            (n.version for p in state.node_pools for n in p.nodes),
            default=step,
        )
        if step.minor - oldest_worker.minor > MAX_WORKER_SKEW:
            raise UpgradeError(
                f"upgrading the control plane to {step} would leave workers on "
                f"{oldest_worker} more than {MAX_WORKER_SKEW} minor versions "
                "behind. upgrade in stages: pin an intermediate version for "
                "both the control plane and workers, upgrade to it, then pin "
                "the final version"
            )
        actions.append(UpgradeControlPlane(step))

    for pool in state.node_pools:
        if pool.version != target.workers or pool.image_id != target.image_id:
            actions.append(UpdateNodePool(pool, target.workers, target.image_id))
        actions.extend(
            ReplaceNode(pool, node)
            for node in pool.nodes
            if node.version != target.workers or node.image_id != target.image_id
        )

    return actions
