from cdk8s import ApiObjectMetadata, Chart, Helm
from constructs import Construct

import cdk8s_plus_29 as kplus

from lab.libs.config import IngressConfig


class NginxIngressController(Chart):
    """
    F5/NGINX Inc.'s NGINX Ingress Controller (github.com/nginx/kubernetes-ingress).

    Not the retired community `kubernetes/ingress-nginx` controller, despite the
    similar name.
    """

    # chart version, not the controller version. see the compatibility matrix:
    # https://docs.nginx.com/nginx-ingress-controller/changelog
    CHART_VERSION = "2.6.4"

    NAMESPACE = "nginx-ingress"

    # adds nginx config to the Ingress's server block. requires
    # `controller.enableSnippets` below.
    SERVER_SNIPPET_ANNOTATION = "nginx.org/server-snippets"

    INGRESS_CLASS_NAME = "nginx"

    def __init__(self, scope: Construct, id_: str, config: IngressConfig):
        super().__init__(scope, id_, namespace=NginxIngressController.NAMESPACE)

        kplus.Namespace(
            self,
            f"{id_}-ns",
            metadata=ApiObjectMetadata(name=NginxIngressController.NAMESPACE),
        )

        Helm(
            self,
            f"{id_}-helm",
            repo="https://helm.nginx.com/stable",
            chart="nginx-ingress",
            version=NginxIngressController.CHART_VERSION,
            release_name="nginx-ingress",
            namespace=NginxIngressController.NAMESPACE,
            values={
                "controller": {
                    "ingressClass": {
                        "name": NginxIngressController.INGRESS_CLASS_NAME,
                        "create": True,
                    },
                    # fully qualified: from k8s 1.34.1 OKE's CRI-O enforces
                    # short-name resolution, so the chart's default
                    # `nginx/nginx-ingress` fails to pull
                    "image": {"repository": "docker.io/nginx/nginx-ingress"},
                    # only plain Ingress objects are used, so skip watching (and
                    # installing CRDs for) VirtualServer/Policy/TransportServer
                    "enableCustomResources": False,
                    # required by the SERVER_SNIPPET_ANNOTATION above. only safe
                    # because we trust the users creating Ingress objects
                    "enableSnippets": True,
                    "service": {
                        "annotations": {
                            "oci.oraclecloud.com/load-balancer-type": "nlb",
                            "oci-network-load-balancer.oraclecloud.com/oci-network-security-groups": config.oci_public_load_balancer_nsg_ocid,
                        },
                        # preserve client source IPs
                        "externalTrafficPolicy": "Local",
                        "ipFamilyPolicy": "SingleStack",
                        "ipFamilies": ["IPv4"],
                    },
                },
            },
        )
