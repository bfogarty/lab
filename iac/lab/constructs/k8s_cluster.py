from cdktn import TerraformModuleProvider

from constructs import Construct

from lab.imports.oke import Oke
from lab.imports.oci.provider import OciProvider


class KubernetesCluster(Construct):
    """
    An OKE cluster with OCI Ampere A1 (Arm) workers.

    Sized to the former PAYG free tier allowance of 4 OCPU and 24 GB RAM.
    """

    # OKE only allows control plane upgrades of one minor version at a time, and
    # workers may lag the control plane by at most three minor versions.
    # upgrade the live cluster out-of-band, then update these to match.
    CONTROL_PLANE_VERSION = "v1.36.1"
    WORKER_NODE_VERSION = "v1.36.1"

    # control upgrades to workers by pinning the image
    # Oracle-Linux-8.10-aarch64-2026.07.20-0-OKE-1.36.1-1578
    PINNED_WORKER_IMAGE = "ocid1.image.oc1.iad.aaaaaaaa27oi5pikg5t3iqqvstrgbsxat7yfkl2gk5jw6vp2eogpng77caxq"

    def __init__(
        self,
        scope: Construct,
        id_: str,
        *,
        name: str,
        oci_provider: OciProvider,
        tenancy_id: str,
        compartment_id: str,
        control_plane_allowed_cidrs: list[str],
    ):
        super().__init__(scope, id_)

        public_load_balancer_rules = {
            "Allow TCP ingress to public load balancers for HTTPS traffic from anywhere": {
                "protocol": 6,
                "port": 443,
                "source": "0.0.0.0/0",
                "source_type": "CIDR_BLOCK",
            },
            "Allow TCP ingress to public load balancers for HTTP traffic from anywhere": {
                "protocol": 6,
                "port": 80,
                "source": "0.0.0.0/0",
                "source_type": "CIDR_BLOCK",
            },
        }

        Oke(
            self,
            f"cluster-{name}",
            cluster_name=name,
            kubernetes_version=KubernetesCluster.CONTROL_PLANE_VERSION,
            tenancy_id=tenancy_id,
            compartment_id=compartment_id,
            # break-glass access to the public API endpoint, so cluster access
            # does not depend only on the tailscale operator. the module ANDs
            # control_plane_is_public with assign_public_ip_to_control_plane
            # (default false), and derives the NSG ingress rule for 6443 from
            # control_plane_allowed_cidrs (default []), so all three are
            # required for a reachable public endpoint.
            #
            # NOTE: enabling this on an existing private-endpoint cluster cannot
            # be done in a single apply. the module gates a PUBLIC_ENDPOINT
            # kube_config data source on these vars alone (not on live cluster
            # state), so plan fails with "Target endpoint is not available"
            # until the endpoint actually exists. enable it out-of-band first,
            # then apply to converge:
            #   oci ce cluster update-endpoint-config \
            #     --cluster-id <ocid> --is-public-ip-enabled true
            control_plane_is_public=True,
            assign_public_ip_to_control_plane=True,
            control_plane_allowed_cidrs=control_plane_allowed_cidrs,
            create_bastion=False,
            create_operator=False,
            worker_pools={
                "default": {
                    "mode": "node-pool",
                    "size": 2,
                    "shape": "VM.Standard.A1.Flex",
                    "ocpus": 2,
                    "memory": 12,
                    "boot_volume_size": 50,
                    "kubernetes_version": KubernetesCluster.WORKER_NODE_VERSION,
                    # node_cycling_* is deliberately not set. OKE restricts node
                    # pool cycling to Enhanced clusters, which are not free.
                    # changing the pinned image or kubernetes_version only
                    # affects new nodes. existing nodes must be cycled one at a
                    # time; OKE cordons and drains each before deleting it:
                    #   oci ce node-pool delete-node --node-pool-id <pool-ocid> \
                    #     --node-id <node-ocid> --is-decrement-size false
                    # then wait for the replacement to reach Ready before the next.
                },
            },
            allow_rules_public_lb=public_load_balancer_rules,
            worker_image_type="custom",
            worker_image_id=KubernetesCluster.PINNED_WORKER_IMAGE,
            providers=[
                TerraformModuleProvider(module_alias="home", provider=oci_provider)
            ],
            # bug in module version >= 5.1.1: when disabling operator, subnets
            # and security groups are still created. here we override the
            # operator to create = "never" while keeping defaults for the rest
            nsgs={
                "bastion": {},
                "operator": {"create": "never"},
                "cp": {},
                "int_lb": {},
                "pub_lb": {},
                "workers": {},
                "pods": {},
            },
            subnets={
                "bastion": {"newbits": 13, "ipv6_cidr": "8, 0"},
                "operator": {"create": "never"},
                "cp": {"newbits": 13, "ipv6_cidr": "8, 2"},
                "int_lb": {"newbits": 11, "ipv6_cidr": "8, 3"},
                "pub_lb": {"newbits": 11, "ipv6_cidr": "8, 4"},
                "workers": {"newbits": 4, "ipv6_cidr": "8, 5"},
                "pods": {"newbits": 2, "ipv6_cidr": "8, 6"},
            },
        )
