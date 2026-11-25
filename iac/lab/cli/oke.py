import json
import shutil
import subprocess
import time
from typing import Annotated, Any

import typer
from rich import print

from lab.cli.sync_imports import missing_imports_hint
from lab.libs.cli import make_envvar, make_typer
from lab.libs.oke import (
    Action,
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
    plan,
)

cli = make_typer()

# OKE work requests for control plane upgrades and node replacements can take
# a while: delete-node drains for up to an hour before giving up
WORK_REQUEST_TIMEOUT_SECONDS = 2 * 60 * 60

POLL_INTERVAL_SECONDS = 30
SETTLE_TIMEOUT_SECONDS = 30 * 60


def oci(*args: str) -> Any:
    """Runs an `oci` CLI command and returns its parsed `data`."""
    result = subprocess.run(
        ["oci", *args, "--output", "json"],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)["data"] if result.stdout.strip() else None


def oci_work_request(*args: str) -> None:
    """Runs an asynchronous `oci` command and waits for its work request."""
    work_request = oci(
        *args,
        "--wait-for-state",
        "SUCCEEDED",
        "--wait-for-state",
        "FAILED",
        "--max-wait-seconds",
        str(WORK_REQUEST_TIMEOUT_SECONDS),
    )
    work_request = work_request or {}
    if (status := work_request.get("status")) != "SUCCEEDED":
        raise UpgradeError(f"work request {work_request.get('id')} ended {status}")


def read_state(cluster_id: str) -> ClusterState:
    cluster = oci("ce", "cluster", "get", "--cluster-id", cluster_id)
    summaries = oci(
        "ce",
        "node-pool",
        "list",
        "--compartment-id",
        cluster["compartment-id"],
        "--cluster-id",
        cluster_id,
        "--all",
    )
    return ClusterState(
        version=Version.parse(cluster["kubernetes-version"]),
        available_upgrades=tuple(
            Version.parse(v) for v in cluster.get("available-kubernetes-upgrades") or []
        ),
        node_pools=tuple(read_node_pool(s["id"]) for s in summaries or []),
    )


def read_node_pool(node_pool_id: str) -> NodePool:
    pool = oci("ce", "node-pool", "get", "--node-pool-id", node_pool_id)
    source = pool["node-source-details"]
    nodes = [n for n in pool.get("nodes") or [] if n["lifecycle-state"] != "DELETED"]
    return NodePool(
        id=pool["id"],
        name=pool["name"],
        version=Version.parse(pool["kubernetes-version"]),
        image_id=source["image-id"],
        boot_volume_size_gbs=source["boot-volume-size-in-gbs"],
        size=pool["node-config-details"]["size"],
        nodes=tuple(
            Node(
                id=n["id"],
                name=n["name"],
                state=n["lifecycle-state"],
                version=Version.parse(n["kubernetes-version"]),
                # the node pool only reports the image new nodes will get, so
                # ask the instance backing each node what it booted from
                image_id=oci("compute", "instance", "get", "--instance-id", n["id"])[
                    "source-details"
                ]["image-id"],
            )
            for n in nodes
        ),
    )


def perform(cluster_id: str, action: Action) -> None:
    match action:
        case UpgradeControlPlane(to=version):
            oci_work_request(
                "ce",
                "cluster",
                "update",
                "--cluster-id",
                cluster_id,
                "--kubernetes-version",
                str(version),
                "--force",
            )
        case UpdateNodePool(pool=pool, version=version, image_id=image_id):
            oci_work_request(
                "ce",
                "node-pool",
                "update",
                "--node-pool-id",
                pool.id,
                "--kubernetes-version",
                str(version),
                "--node-source-details",
                json.dumps(
                    {
                        "sourceType": "IMAGE",
                        "imageId": image_id,
                        "bootVolumeSizeInGBs": pool.boot_volume_size_gbs,
                    }
                ),
                "--force",
            )
        case ReplaceNode(pool=pool, node=node):
            # OKE cordons and drains the node first, respecting
            # PodDisruptionBudgets, and keeps the pool size so a replacement
            # is created from the pool's current version and image
            oci_work_request(
                "ce",
                "node-pool",
                "delete-node",
                "--node-pool-id",
                pool.id,
                "--node-id",
                node.id,
                "--is-decrement-size",
                "false",
                "--force",
            )
        case WaitForNodePool():
            time.sleep(POLL_INTERVAL_SECONDS)


def read_target() -> Target:
    # Requires the generated `imports` package, which may not exist yet.
    with missing_imports_hint():
        from lab.constructs import KubernetesCluster

    return Target(
        control_plane=Version.parse(KubernetesCluster.CONTROL_PLANE_VERSION),
        workers=Version.parse(KubernetesCluster.WORKER_NODE_VERSION),
        image_id=KubernetesCluster.PINNED_WORKER_IMAGE,
    )


@cli.command()
def upgrade(
    cluster_id: Annotated[
        str,
        typer.Option(envvar=make_envvar("OKE_CLUSTER_ID"), help="OKE cluster OCID"),
    ],
    execute: Annotated[
        bool,
        typer.Option("--execute", help="Make the changes instead of listing them."),
    ] = False,
) -> None:
    """
    Upgrades a live OKE cluster to the versions and image pinned in
    `KubernetesCluster`.

    Steps the control plane one minor version at a time, updates each node
    pool, then replaces outdated nodes one at a time. Safe to re-run: every
    step is chosen from the cluster's current state. Afterwards, apply the
    Terraform stack; it should have nothing left to change.

    Requires the `oci` CLI on PATH, configured for the cluster's tenancy.
    """
    if shutil.which("oci") is None:
        print("[red]`oci` not found on PATH.[/red]")
        raise typer.Exit(1)

    target = read_target()
    settling_since: float | None = None

    try:
        while actions := plan(read_state(cluster_id), target):
            if not execute:
                print("Would:")
                for action in actions:
                    print(f"  - {action}")
                if isinstance(actions[0], UpgradeControlPlane) and (
                    actions[0].to != target.control_plane
                ):
                    print(
                        "  - continue one minor version at a time to "
                        f"{target.control_plane}"
                    )
                print("Re-run with --execute to make these changes.")
                return

            action = actions[0]
            if isinstance(action, WaitForNodePool):
                settling_since = settling_since or time.monotonic()
                if time.monotonic() - settling_since > SETTLE_TIMEOUT_SECONDS:
                    raise UpgradeError(f"timed out: {action}")
            else:
                settling_since = None
                print(f"[bold]{action}[/bold]")

            perform(cluster_id, action)
    except UpgradeError as e:
        print(f"[red]{e}[/red]")
        raise typer.Exit(1) from e
    except subprocess.CalledProcessError as e:
        print(f"[red]`oci` failed (exit {e.returncode}):[/red]\n{e.stderr}")
        raise typer.Exit(1) from e

    print(
        f"[green]Cluster is on {target.control_plane} with workers on "
        f"{target.workers}.[/green] Apply the Terraform stack to confirm "
        "there is no drift."
    )


def register_oke_cli(app: typer.Typer) -> None:
    app.add_typer(cli, name="oke")
