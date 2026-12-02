import json
from pathlib import Path

import yaml

ROOT = Path(__file__).parent.parent
DEPLOY = ROOT / "deploy"
HANDLERS = ROOT / "src" / "resilops" / "handlers.py"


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
    cluster_role = find(docs, "ClusterRole", "resilops-controller")
    assert all("deployments" not in rule["resources"] for rule in cluster_role["rules"])
    assert all("delete" not in rule["verbs"] for rule in cluster_role["rules"])

    role = find(docs, "Role", "resilops-controller-workloads")
    assert role["metadata"]["namespace"] == "default"
    deployment_rule = next(rule for rule in role["rules"] if "deployments" in rule["resources"])
    assert deployment_rule["verbs"] == ["get", "patch"]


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
    ]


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
    panels = dashboard()["panels"]
    assert panels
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