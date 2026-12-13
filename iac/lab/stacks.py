from constructs import Construct
from cdktn import TerraformStack, TerraformVariable

from lab.imports.oci.provider import OciProvider
from lab.imports.oci.identity_compartment import IdentityCompartment

from lab.constructs import Budget, KubernetesCluster, PrivateContainerRepository


class Lab(TerraformStack):
    def __init__(
        self,
        scope: Construct,
        id: str,
    ):
        super().__init__(scope, id)

        tenancy_ocid = TerraformVariable(self, "oci_tenancy_ocid", type="string")
        user_ocid = TerraformVariable(self, "oci_user_ocid", type="string")
        fingerprint = TerraformVariable(self, "oci_fingerprint", type="string")
        region = TerraformVariable(self, "oci_region", type="string")
        private_key = TerraformVariable(
            self, "oci_private_key", type="string", sensitive=True
        )

        alerts_email = TerraformVariable(self, "alerts_email", type="string")

        # no default: the allowlist is deployment-specific, and a default that
        # works everywhere would be too permissive. plan fails until it is set.
        control_plane_allowed_cidrs = TerraformVariable(
            self,
            "control_plane_allowed_cidrs",
            type="list(string)",
            description="Source CIDRs allowed to reach the public Kubernetes API endpoint",
        )

        oci = OciProvider(
            self,
            "oci",
            tenancy_ocid=tenancy_ocid.string_value,
            user_ocid=user_ocid.string_value,
            fingerprint=fingerprint.string_value,
            region=region.string_value,
            private_key=private_key.string_value,
        )

        Budget(
            self,
            "budget",
            name="primary",
            compartment_id=tenancy_ocid.string_value,
            amount=15,
            forecasted_alert_thresholds=[100.0, 200.0],
            actual_alert_thresholds=[50.0, 100.0, 200.0],
            alert_recipients=[alerts_email.string_value],
        )

        lab = IdentityCompartment(
            self,
            "compartment-lab",
            compartment_id=tenancy_ocid.string_value,
            description="Lab",
            name="lab",
        )

        KubernetesCluster(
            self,
            "cluster-lab",
            name="lab",
            oci_provider=oci,
            tenancy_id=tenancy_ocid.string_value,
            compartment_id=lab.compartment_id,
            control_plane_allowed_cidrs=control_plane_allowed_cidrs.list_value,
        )

        PrivateContainerRepository(
            self,
            "brnfgrty",
            name="brnfgrty.com",
            compartment_id=lab.id,
        ).repository.import_from("ocid1.containerrepo.oc1.iad.0.idzkli5izemj.aaaaaaaaox7fdqsjcnyrklyzilcs2rfbufnoxr4nwgw36ffvl65u7wuqn6kq")

        PrivateContainerRepository(
            self,
            "flights-mcp",
            name="flights-mcp",
            compartment_id=lab.id,
        )
