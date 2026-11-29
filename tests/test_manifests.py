from pathlib import Path

import yaml

MANIFEST = Path(__file__).parent.parent / "deploy" / "manager.yaml"


def load_docs():
    return [doc for doc in yaml.safe_load_all(MANIFEST.read_text()) if doc]


def test_manifest_parses():
    kinds = [doc["kind"] for doc in load_docs()]
    assert kinds == [
        "Namespace",
        "ServiceAccount",
        "ClusterRole",
        "ClusterRoleBinding",
        "Role",
        "RoleBinding",
        "Deployment",
    ]

def test_controller_container_is_hardened():
    deployment = next(doc for doc in load_docs() if doc["kind"] == "Deployment")
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    security = container["securityContext"]
    assert security["readOnlyRootFilesystem"] is True
    assert security["allowPrivilegeEscalation"] is False