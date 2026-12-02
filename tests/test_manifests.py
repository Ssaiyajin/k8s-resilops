import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).parent.parent
DEPLOY = ROOT / "deploy"
HANDLERS = ROOT / "src" / "resilops" / "handlers.py"
WORKFLOW = ROOT / ".github" / "workflows" / "pipeline.yml"


def load(name):
    return [doc for doc in yaml.safe_load_all((DEPLOY / name).read_text()) if doc]


def find(docs, kind, name):
    return next(d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name)


def datasource():
    config = find(load("monitoring.yaml"), "ConfigMap", "grafana-datasources")
    return yaml.safe_load(config["data"]["datasource.yaml"])["datasources"][0]


def dashboard():
    config = find(load("monitoring.yaml"), "ConfigMap", "grafana-dashboards")
    return json.loads(config["data"]["resilops.json"])


def test_manager_manifest_parses():
    kinds = [doc["kind"] for doc in load("manager.yaml")]
    assert kinds == [
        "Namespace",
        "ServiceAccount",
        "ClusterRole",
        "ClusterRoleBinding",
        "Role",
        "RoleBinding",
        "Role",
        "RoleBinding",
        "Deployment",
        "NetworkPolicy",
        "Service",
    ]


def test_controller_container_is_hardened():
    deployment = find(load("manager.yaml"), "Deployment", "resilops-controller")
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    security = container["securityContext"]
    assert security["readOnlyRootFilesystem"] is True
    assert security["allowPrivilegeEscalation"] is False


def test_workload_write_permissions_are_namespace_scoped():
    docs = load("manager.yaml")
    role = find(docs, "Role", "resilops-controller-workloads")
    assert role["metadata"]["namespace"] == "default"
    assert {
        tuple(rule["resources"]): (rule["apiGroups"], rule["verbs"])
        for rule in role["rules"]
    } == {
        ("pods",): ([""], ["get", "list", "watch"]),
        ("replicasets",): (["apps"], ["get"]),
        ("deployments",): (["apps"], ["get", "patch"]),
        ("events",): ([""], ["create", "patch"]),
    }



def test_cluster_discovery_permissions_are_read_only_and_minimal():
    docs = load("manager.yaml")
    role = find(docs, "ClusterRole", "resilops-controller-discovery")
    assert {
        (tuple(rule["apiGroups"]), tuple(rule["resources"])): tuple(rule["verbs"])
        for rule in role["rules"]
    } == {
        (("apiextensions.k8s.io",), ("customresourcedefinitions",)): ("list", "watch"),
        (("",), ("namespaces",)): ("get", "list", "watch"),
    }

    binding = find(docs, "ClusterRoleBinding", "resilops-controller-discovery")
    assert binding["roleRef"] == {
        "apiGroup": "rbac.authorization.k8s.io",
        "kind": "ClusterRole",
        "name": "resilops-controller-discovery",
    }
    assert binding["subjects"] == [
        {
            "kind": "ServiceAccount",
            "name": "resilops-controller",
            "namespace": "resilops-system",
        }
    ]


def test_controller_metrics_ingress_is_limited_to_prometheus():
    policy = find(load("manager.yaml"), "NetworkPolicy", "resilops-controller-ingress")
    metrics_rule = next(rule for rule in policy["spec"]["ingress"] if rule["ports"][0]["port"] == 8000)
    source = metrics_rule["from"][0]
    assert source["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"] == "monitoring"
    assert source["podSelector"]["matchLabels"] == {"app": "prometheus"}


def test_metrics_service_points_at_the_metrics_port():
    docs = load("manager.yaml")
    deployment = find(docs, "Deployment", "resilops-controller")
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    ports = {p["name"]: p["containerPort"] for p in container["ports"]}
    service = find(docs, "Service", "resilops-controller-metrics")
    assert ports["metrics"] == 8000
    assert service["spec"]["selector"] == deployment["spec"]["template"]["metadata"]["labels"]
    assert service["spec"]["ports"][0]["port"] == 8000
    assert service["spec"]["ports"][0]["targetPort"] == "metrics"


def test_monitoring_manifest_parses():
    kinds = [doc["kind"] for doc in load("monitoring.yaml")]
    assert kinds == [
        "Namespace",
        "ConfigMap",
        "Deployment",
        "Service",
        "ConfigMap",
        "ConfigMap",
        "ConfigMap",
        "Deployment",
        "Service",
        "NetworkPolicy",
        "NetworkPolicy",
    ]


def test_grafana_requires_secret_password_and_disables_anonymous_access():
    deployment = find(load("monitoring.yaml"), "Deployment", "grafana")
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    env = {item["name"]: item for item in container["env"]}
    assert env["GF_AUTH_ANONYMOUS_ENABLED"]["value"] == "false"
    assert env["GF_SECURITY_ADMIN_PASSWORD"]["valueFrom"]["secretKeyRef"] == {
        "name": "grafana-admin",
        "key": "password",
    }
    assert not any("admin:admin" in str(item) for item in container["env"])


def test_monitoring_ingress_is_limited_to_its_namespace():
    docs = load("monitoring.yaml")
    grafana_policy = find(docs, "NetworkPolicy", "monitoring-ingress")
    assert grafana_policy["spec"]["policyTypes"] == ["Ingress"]
    assert grafana_policy["spec"]["podSelector"]["matchLabels"] == {"app": "grafana"}
    grafana_rule = grafana_policy["spec"]["ingress"][0]
    assert grafana_rule["from"][0]["namespaceSelector"]["matchLabels"] == {
        "kubernetes.io/metadata.name": "monitoring"
    }
    assert grafana_rule["ports"] == [{"protocol": "TCP", "port": 3000}]

    prometheus_policy = find(docs, "NetworkPolicy", "prometheus-ingress")
    assert prometheus_policy["spec"]["policyTypes"] == ["Ingress"]
    assert prometheus_policy["spec"]["podSelector"]["matchLabels"] == {"app": "prometheus"}
    prometheus_rule = prometheus_policy["spec"]["ingress"][0]
    assert prometheus_rule["from"][0]["namespaceSelector"]["matchLabels"] == {
        "kubernetes.io/metadata.name": "monitoring"
    }
    assert prometheus_rule["from"][0]["podSelector"]["matchLabels"] == {"app": "grafana"}
    assert prometheus_rule["ports"] == [{"protocol": "TCP", "port": 9090}]


def test_monitoring_containers_use_restricted_pod_and_container_security():
    docs = load("monitoring.yaml")
    for name in ("prometheus", "grafana"):
        deployment = find(docs, "Deployment", name)
        pod_spec = deployment["spec"]["template"]["spec"]
        container = pod_spec["containers"][0]
        assert pod_spec["automountServiceAccountToken"] is False
        assert pod_spec["securityContext"]["runAsNonRoot"] is True
        assert pod_spec["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
        assert container["securityContext"]["allowPrivilegeEscalation"] is False
        assert container["securityContext"]["readOnlyRootFilesystem"] is True
        assert container["securityContext"]["capabilities"]["drop"] == ["ALL"]
        assert "cpu" in container["resources"]["limits"]
        assert "startupProbe" in container
        assert "livenessProbe" in container


def test_prometheus_scrapes_the_controller_service():
    service = find(load("manager.yaml"), "Service", "resilops-controller-metrics")
    expected = (
        f"{service['metadata']['name']}.{service['metadata']['namespace']}"
        f".svc:{service['spec']['ports'][0]['port']}"
    )
    config_map = find(load("monitoring.yaml"), "ConfigMap", "prometheus-config")
    config = yaml.safe_load(config_map["data"]["prometheus.yml"])
    targets = [
        target
        for job in config["scrape_configs"]
        for static in job["static_configs"]
        for target in static["targets"]
    ]
    assert expected in targets


def test_grafana_datasource_points_at_prometheus():
    prometheus = find(load("monitoring.yaml"), "Service", "prometheus")
    port = prometheus["spec"]["ports"][0]["port"]
    source = datasource()
    assert source["type"] == "prometheus"
    assert source["url"] == f"http://prometheus:{port}"


def test_dashboard_is_valid_and_uses_the_datasource():
    uid = datasource()["uid"]
    overview = dashboard()
    panels = overview["panels"]
    assert panels
    assert overview["title"] == "ResilOps | Recovery Overview"
    assert {
        "Controller status",
        "Deployment restarts",
        "Active cooldowns",
        "Controller errors",
        "Stuck pods reported",
    }.issubset({panel["title"] for panel in panels})
    assert '.title == "' + overview["title"] + '"' in WORKFLOW.read_text()
    for panel in panels:
        assert panel["datasource"]["uid"] == uid


def test_dashboard_queries_real_metrics():
    exprs = " ".join(t["expr"] for p in dashboard()["panels"] for t in p["targets"])
    source = HANDLERS.read_text()
    for metric in [
        "resilops_deployments_restarted_total",
        "resilops_rule_evaluations_total",
        "resilops_errors_total",
        "resilops_pods_stuck_reported_total",
        "resilops_cooldown_owners",
    ]:
        assert metric in exprs
        assert metric.removesuffix("_total") in source
    time_series = [panel for panel in dashboard()["panels"] if panel["type"] == "timeseries"]
    assert len(time_series) == 4
    assert all(
        "or on() vector(0)" in target["expr"]
        for panel in time_series
        for target in panel["targets"]
    )


def test_example_workloads_have_the_labels_ci_selects_on():
    for name in ("crasher", "badimage"):
        file = "crasher.yaml" if name == "crasher" else "bad-image.yaml"
        deployment = yaml.safe_load((ROOT / "examples" / file).read_text())
        assert deployment["kind"] == "Deployment"
        assert deployment["metadata"]["name"] == name
        assert deployment["spec"]["selector"]["matchLabels"] == {"app": name}
        assert deployment["spec"]["template"]["metadata"]["labels"] == {"app": name}
        assert deployment["spec"]["template"]["metadata"]["annotations"] == {
            "resilops.io/enabled": "true"
        }


def test_runtime_images_are_pinned_to_digests():
    manager = find(load("manager.yaml"), "Deployment", "resilops-controller")
    assert manager["spec"]["template"]["spec"]["containers"][0]["image"] == "resilops:dev"

    monitoring = load("monitoring.yaml")
    for deployment_name in ("prometheus", "grafana"):
        deployment = find(monitoring, "Deployment", deployment_name)
        image = deployment["spec"]["template"]["spec"]["containers"][0]["image"]
        assert "@sha256:" in image

    crasher = yaml.safe_load((ROOT / "examples" / "crasher.yaml").read_text())
    image = crasher["spec"]["template"]["spec"]["containers"][0]["image"]
    assert "@sha256:" in image


def test_python_dependency_lock_uses_hashes():
    runtime_lock = (ROOT / "requirements.lock").read_text()
    dev_lock = (ROOT / "requirements-dev.lock").read_text()
    assert "--hash=sha256:" in runtime_lock
    assert "--hash=sha256:" in dev_lock
    assert "pytest==" not in runtime_lock.lower()
    assert "pytest==9.2.0" in dev_lock.lower()


def test_ci_actions_are_pinned_and_image_provenance_is_attested():
    workflow = WORKFLOW.read_text()
    uses = re.findall(r"^\s+uses:\s+([^\s#]+)", workflow, re.MULTILINE)
    assert uses
    assert all(re.search(r"@[0-9a-f]{40}$", action) for action in uses)
    assert "actions/attest-build-provenance@" in workflow
    assert "attestations: write" in workflow
    assert "ignore-unfixed: true" in workflow
    assert "severity: LOW,MEDIUM,HIGH,CRITICAL" in workflow
    assert "type=sha,format=long" in workflow
    assert "value=latest" not in workflow
    assert "value=dev" not in workflow


def test_controller_image_uses_digest_and_hash_locked_requirements():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert re.search(r"^FROM\s+\S+@sha256:[0-9a-f]{64}$", dockerfile, re.MULTILINE)
    assert "apt-get update" in dockerfile
    assert "apt-get upgrade -y" in dockerfile
    assert "pip install --no-cache-dir --require-hashes -r requirements.lock" in dockerfile
    assert '"--namespace", "default"' in dockerfile