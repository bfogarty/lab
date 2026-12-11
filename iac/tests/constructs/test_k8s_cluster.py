import json
from typing import Any

import cdktn
import pytest

from lab.constructs import KubernetesCluster
from lab.imports.oci.provider import OciProvider


# RFC 5737 documentation range
ALLOWED_CIDRS = ["203.0.113.0/24"]


class TestKubernetesCluster:
    @pytest.fixture(scope="class")
    def module(self) -> dict[str, Any]:
        stack = cdktn.TerraformStack(cdktn.Testing.app(), "test")
        KubernetesCluster(
            stack,
            "cluster",
            name="test",
            oci_provider=OciProvider(stack, "oci"),
            tenancy_id="tenancy",
            compartment_id="compartment",
            control_plane_allowed_cidrs=ALLOWED_CIDRS,
        )

        synth = json.loads(cdktn.Testing.synth(stack))
        (module,) = synth["module"].values()
        return module

    def test_control_plane_endpoint_is_public(self, module: dict[str, Any]) -> None:
        # the module needs both flags to assign a public IP
        assert module["control_plane_is_public"] is True
        assert module["assign_public_ip_to_control_plane"] is True

    def test_control_plane_allows_only_configured_cidrs(
        self, module: dict[str, Any]
    ) -> None:
        assert ALLOWED_CIDRS == module["control_plane_allowed_cidrs"]
