from collections.abc import Generator
from typing import Any
from lab.charts.nginx_ingress_controller import NginxIngressController
import pytest
import cdk8s

from lab.libs.config import IngressConfig
from tests.utils import get_resource


CONFIG = IngressConfig(
    oci_public_load_balancer_nsg_ocid="ocid",
)


class TestNginxIngressController:
    @pytest.fixture(scope="class")
    def chart(self) -> Generator[list[Any], None, None]:
        yield NginxIngressController(
            cdk8s.Testing.app(),
            "nginx-ingress",
            CONFIG,
        ).to_json()

    def test_includes_deployment(self, chart: list[Any]) -> None:
        assert get_resource(chart, "Deployment", "nginx-ingress-controller")

    def test_service_uses_nlb(self, chart: list[Any]) -> None:
        svc = get_resource(chart, "Service", "nginx-ingress-controller")
        assert {
            "oci.oraclecloud.com/load-balancer-type": "nlb",
            "oci-network-load-balancer.oraclecloud.com/oci-network-security-groups": CONFIG.oci_public_load_balancer_nsg_ocid,
        }.items() <= svc["metadata"]["annotations"].items()

    def test_service_is_an_ipv4_load_balancer_preserving_client_ips(
        self, chart: list[Any]
    ) -> None:
        svc = get_resource(chart, "Service", "nginx-ingress-controller")
        assert "LoadBalancer" == svc["spec"]["type"]
        assert "Local" == svc["spec"]["externalTrafficPolicy"]
        assert "SingleStack" == svc["spec"]["ipFamilyPolicy"]
        assert ["IPv4"] == svc["spec"]["ipFamilies"]

    def test_creates_ingress_class(self, chart: list[Any]) -> None:
        ing_class = get_resource(
            chart, "IngressClass", NginxIngressController.INGRESS_CLASS_NAME
        )
        assert "nginx.org/ingress-controller" == ing_class["spec"]["controller"]

    def test_snippets_are_enabled(self, chart: list[Any]) -> None:
        deploy = get_resource(chart, "Deployment", "nginx-ingress-controller")
        args = deploy["spec"]["template"]["spec"]["containers"][0]["args"]
        assert "-enable-snippets=true" in args

    def test_custom_resources_are_disabled(self, chart: list[Any]) -> None:
        deploy = get_resource(chart, "Deployment", "nginx-ingress-controller")
        args = deploy["spec"]["template"]["spec"]["containers"][0]["args"]
        assert "-enable-custom-resources=false" in args

        assert not [x for x in chart if x.get("kind") == "CustomResourceDefinition"]

    def test_image_is_fully_qualified(self, chart: list[Any]) -> None:
        # OKE's CRI-O enforces short-name resolution from k8s 1.34.1 onwards
        deploy = get_resource(chart, "Deployment", "nginx-ingress-controller")
        image = deploy["spec"]["template"]["spec"]["containers"][0]["image"]
        assert image.startswith("docker.io/nginx/nginx-ingress:"), image
