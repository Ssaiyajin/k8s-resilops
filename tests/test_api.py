import json
import time
from types import SimpleNamespace

import pytest
from kubernetes.client.rest import ApiException
from prometheus_client import REGISTRY

from src.resilops import handlers


CRASH = {
    "containerStatuses": [
        {"name": "app", "restartCount": 6, "state": {"waiting": {"reason": "CrashLoopBackOff"}}}
    ]
}
BASELINE = {
    "containerStatuses": [
        {"name": "app", "restartCount": 0, "state": {"waiting": {"reason": "CrashLoopBackOff"}}}
    ]
}
STUCK = {
    "containerStatuses": [
        {"name": "app", "restartCount": 0, "state": {"waiting": {"reason": "ImagePullBackOff"}}}
    ]
}
OWNED_POD = {
    "uid": "pod-1",
    "annotations": {handlers.OPT_IN_ANNOTATION: "true"},
    "ownerReferences": [
        {"kind": "ReplicaSet", "name": "crasher-rs", "uid": "rs-1", "controller": True}
    ],
}


class FakeLogger:
    def __init__(self):
        self.records = []

    def info(self, msg):
        self.records.append(("info", msg))

    def warning(self, msg):
        self.records.append(("warning", msg))

    def error(self, msg):
        self.records.append(("error", msg))

    def levels(self):
        return [level for level, _ in self.records]


class FakeCoreApi:
    def __init__(self, data=None, read_error=None, write_error=None):
        self.data = data
        self.read_error = read_error
        self.write_error = write_error
        self.created = 0
        self.replaced = 0
        self.replaced_resource_version = None

    def read_namespaced_config_map(self, name, namespace):
        if self.read_error:
            raise self.read_error
        if self.data is None:
            raise ApiException(status=404, reason="Not Found")
        return SimpleNamespace(
            data=dict(self.data),
            metadata=SimpleNamespace(resource_version="resource-version-1"),
        )

    def replace_namespaced_config_map(self, name, namespace, body):
        if self.write_error:
            raise self.write_error
        if self.data is None:
            raise ApiException(status=404, reason="Not Found")
        self.data = dict(body.data)
        self.replaced_resource_version = body.metadata.resource_version
        self.replaced += 1

    def create_namespaced_config_map(self, namespace, body):
        if self.write_error:
            raise self.write_error
        self.data = dict(body.data)
        self.created += 1


def _owner(kind, name, uid):
    return SimpleNamespace(kind=kind, name=name, uid=uid, controller=True)


class FakeAppsApi:
    def __init__(self, patch_error=None, opt_in=True, replica_set_uid="rs-1"):
        self.patch_error = patch_error
        self.replica_set = SimpleNamespace(
            metadata=SimpleNamespace(
                uid=replica_set_uid,
                owner_references=[_owner("Deployment", "crasher", "deployment-1")],
            )
        )
        annotations = {handlers.OPT_IN_ANNOTATION: "true"} if opt_in else {}
        self.deployment = SimpleNamespace(
            metadata=SimpleNamespace(uid="deployment-1", name="crasher"),
            spec=SimpleNamespace(
                template=SimpleNamespace(metadata=SimpleNamespace(annotations=annotations))
            ),
        )
        self.patches = []

    def read_namespaced_replica_set(self, name, namespace):
        return self.replica_set

    def read_namespaced_deployment(self, name, namespace):
        return self.deployment

    def patch_namespaced_deployment(self, name, namespace, body):
        if self.patch_error:
            raise self.patch_error
        self.patches.append((name, namespace, body))


@pytest.fixture(autouse=True)
def clean_state():
    handlers._last_action.clear()
    handlers._restart_observations.clear()
    handlers._reported.clear()
    handlers._state_loaded = False
    yield
    handlers._last_action.clear()
    handlers._restart_observations.clear()
    handlers._reported.clear()
    handlers._state_loaded = False


@pytest.fixture
def events(monkeypatch):
    recorded = []
    monkeypatch.setattr(handlers.kopf, "event", lambda body, **kw: recorded.append(kw))
    return recorded


def install(monkeypatch, core_api, apps_api=None):
    monkeypatch.setattr(handlers.client, "CoreV1Api", lambda: core_api)
    monkeypatch.setattr(handlers.client, "AppsV1Api", lambda: apps_api or FakeAppsApi())


def run_watch(meta=OWNED_POD, status=CRASH, namespace="default", name="crasher-1"):
    logger = FakeLogger()
    handlers.watch_pods(
        event={},
        status=status,
        meta=meta,
        name=name,
        namespace=namespace,
        body={},
        logger=logger,
    )
    return logger


def run_crash_after_baseline(core_api, meta=OWNED_POD, apps_api=None, events=None):
    run_watch(meta=meta, status=BASELINE)
    return run_watch(meta=meta, status=CRASH)


def metric(name, labels=None):
    return REGISTRY.get_sample_value(name, labels or {}) or 0.0


def test_labeled_metrics_are_exposed_at_zero_before_events():
    assert REGISTRY.get_sample_value(
        "resilops_rule_evaluations_total",
        {"result": "state_error"},
    ) == 0.0
    assert REGISTRY.get_sample_value(
        "resilops_errors_total",
        {"operation": "restart_deployment"},
    ) == 0.0
    assert REGISTRY.get_sample_value(
        "resilops_pods_stuck_reported_total",
        {"reason": "ImagePullBackOff"},
    ) == 0.0


def test_load_state_returns_empty_when_configmap_missing():
    assert handlers.load_state(FakeCoreApi(data=None)) == ({}, {})


def test_load_state_reads_legacy_cooldown_and_prunes(monkeypatch):
    monkeypatch.setattr(handlers, "time", SimpleNamespace(time=lambda: 1000.0))
    data = {
        "old": str(1000.0 - handlers.COOLDOWN_SECONDS - 1),
        "new": "990.0",
    }
    assert handlers.load_state(FakeCoreApi(data=data)) == ({"new": 990.0}, {})


def test_load_state_reads_restart_history(monkeypatch):
    monkeypatch.setattr(handlers, "time", SimpleNamespace(time=lambda: 1000.0))
    state = {
        "cooldowns": {"deployment-1": 990},
        "restart_observations": {"pod-1.app": {"count": 6, "timestamps": [300, 999]}},
    }
    api = FakeCoreApi(data={handlers.STATE_KEY: json.dumps(state)})
    cooldowns, observations = handlers.load_state(api)
    assert cooldowns == {"deployment-1": 990.0}
    assert observations == {"pod-1.app": {"count": 6, "timestamps": [999.0]}}


def test_save_state_creates_configmap_when_missing():
    api = FakeCoreApi(data=None)
    handlers.save_state(api, {"deployment-1": 1.5}, {"pod-1.app": {"count": 6, "timestamps": [1.5]}})
    assert api.created == 1
    assert json.loads(api.data[handlers.STATE_KEY]) == {
        "cooldowns": {"deployment-1": 1.5},
        "restart_observations": {"pod-1.app": {"count": 6, "timestamps": [1.5]}},
    }


def test_save_state_replaces_existing_configmap():
    api = FakeCoreApi(data={handlers.STATE_KEY: "{}"})
    handlers.save_state(api, {"deployment-1": 1.5}, {})
    assert api.replaced == 1
    assert api.replaced_resource_version == "resource-version-1"
    assert json.loads(api.data[handlers.STATE_KEY])["cooldowns"] == {"deployment-1": 1.5}


def test_ensure_state_loaded_retries_after_transient_failure(monkeypatch):
    monkeypatch.setattr(handlers, "time", SimpleNamespace(time=lambda: 1001.0))
    api = FakeCoreApi(read_error=ApiException(status=500, reason="boom"))
    install(monkeypatch, api)
    logger = FakeLogger()

    assert handlers.ensure_state_loaded(logger) is False
    assert handlers._state_loaded is False

    api.read_error = None
    api.data = {handlers.STATE_KEY: '{"cooldowns":{"deployment-1":1000},"restart_observations":{}}'}
    assert handlers.ensure_state_loaded(logger) is True
    assert handlers._state_loaded is True
    assert handlers._last_action == {"deployment-1": 1000.0}
    assert len([r for r in logger.records if r[0] == "error"]) == 1


def test_startup_loads_persisted_state(monkeypatch):
    api = FakeCoreApi(
        data={
            handlers.STATE_KEY: json.dumps(
                {"cooldowns": {"deployment-1": time.time()}, "restart_observations": {}}
            )
        }
    )
    install(monkeypatch, api)
    config_loads = []
    monkeypatch.setattr(handlers.config, "load_incluster_config", lambda: config_loads.append(True))
    monkeypatch.setattr(handlers, "start_http_server", lambda port: None)

    handlers.start_metrics(logger=FakeLogger())

    assert config_loads == [True]
    assert handlers._state_loaded is True
    assert "deployment-1" in handlers._last_action


def test_watch_retries_state_load_before_acting(monkeypatch, events):
    core_api = FakeCoreApi(read_error=ApiException(status=500, reason="temporary"))
    apps_api = FakeAppsApi()
    install(monkeypatch, core_api, apps_api)

    run_watch()
    assert apps_api.patches == []
    assert handlers._state_loaded is False

    core_api.read_error = None
    core_api.data = {
        handlers.STATE_KEY: json.dumps(
            {
                "cooldowns": {},
                "restart_observations": {
                    "pod-1.app": {"count": 0, "timestamps": []},
                },
            }
        )
    }
    run_watch()

    assert handlers._state_loaded is True
    assert len(apps_api.patches) == 1


def test_ensure_state_loaded_only_reads_once(monkeypatch):
    monkeypatch.setattr(handlers, "time", SimpleNamespace(time=lambda: 1001.0))
    api = FakeCoreApi(data={handlers.STATE_KEY: '{"cooldowns":{"deployment-1":1000}}'})
    install(monkeypatch, api)
    assert handlers.ensure_state_loaded(FakeLogger()) is True
    api.data = {handlers.STATE_KEY: '{"cooldowns":{"deployment-2":1000}}'}
    assert handlers.ensure_state_loaded(FakeLogger()) is True
    assert set(handlers._last_action) == {"deployment-1"}


def test_resolve_deployment_rejects_stale_replicaset():
    api = FakeAppsApi(replica_set_uid="replaced-rs")
    assert handlers.resolve_deployment(api, "default", OWNED_POD) is None


def test_resolve_deployment_requires_deployment_opt_in():
    api = FakeAppsApi(opt_in=False)
    assert handlers.resolve_deployment(api, "default", OWNED_POD) is None


def test_watch_restarts_deployment_and_persists_state(monkeypatch, events):
    core_api = FakeCoreApi()
    apps_api = FakeAppsApi()
    install(monkeypatch, core_api, apps_api)

    run_crash_after_baseline(core_api, apps_api=apps_api)

    assert len(apps_api.patches) == 1
    name, namespace, body = apps_api.patches[0]
    assert (name, namespace) == ("crasher", "default")
    assert handlers.RESTART_ANNOTATION in body["spec"]["template"]["metadata"]["annotations"]
    assert "deployment-1" in handlers._last_action
    assert events[0]["reason"] == "DeploymentRestarted"
    assert events[0]["type"] == "Warning"


def test_watch_dry_run_does_not_patch_or_count_a_restart(monkeypatch, events):
    monkeypatch.setattr(handlers, "DRY_RUN", True)
    core_api = FakeCoreApi()
    apps_api = FakeAppsApi()
    install(monkeypatch, core_api, apps_api)
    labels = {"namespace": "default"}
    before = metric("resilops_deployments_restarted_total", labels)

    run_crash_after_baseline(core_api, apps_api=apps_api)

    assert apps_api.patches == []
    assert events == []
    assert handlers._last_action == {}
    assert metric("resilops_deployments_restarted_total", labels) == before


def test_watch_failed_restart_increments_error_metric(monkeypatch, events):
    core_api = FakeCoreApi()
    apps_api = FakeAppsApi(patch_error=ApiException(status=500, reason="boom"))
    install(monkeypatch, core_api, apps_api)
    before = metric("resilops_errors_total", {"operation": "restart_deployment"})

    logger = run_crash_after_baseline(core_api, apps_api=apps_api)

    assert apps_api.patches == []
    assert events == []
    assert handlers._last_action == {}
    assert metric("resilops_errors_total", {"operation": "restart_deployment"}) == before + 1
    assert "error" in logger.levels()


def test_watch_respects_persisted_deployment_cooldown(monkeypatch, events):
    cooldown_timestamp = time.time()
    core_api = FakeCoreApi(
        data={
            handlers.STATE_KEY: json.dumps(
                {
                    "cooldowns": {"deployment-1": cooldown_timestamp},
                    "restart_observations": {
                        "pod-1.app": {
                            "count": 6,
                            "timestamps": [cooldown_timestamp] * handlers.RESTART_THRESHOLD,
                        }
                    },
                }
            )
        }
    )
    apps_api = FakeAppsApi()
    install(monkeypatch, core_api, apps_api)

    logger = run_watch(status=CRASH)

    assert apps_api.patches == []
    assert events == []
    assert handlers._last_action == {"deployment-1": cooldown_timestamp}
    assert any("Deployment is in cooldown" in message for _, message in logger.records)


def test_watch_does_not_act_without_opt_in(monkeypatch, events):
    core_api = FakeCoreApi()
    apps_api = FakeAppsApi()
    install(monkeypatch, core_api, apps_api)
    meta = {**OWNED_POD, "annotations": {}}

    run_watch(meta=meta)

    assert apps_api.patches == []
    assert events == []
    assert handlers._state_loaded is False


def test_watch_reports_stuck_pod_once(monkeypatch, events):
    core_api = FakeCoreApi()
    apps_api = FakeAppsApi()
    install(monkeypatch, core_api, apps_api)
    labels = {"reason": "ImagePullBackOff"}
    before = metric("resilops_pods_stuck_reported_total", labels)

    run_watch(status=STUCK)
    run_watch(status=STUCK)

    assert apps_api.patches == []
    assert len(events) == 1
    assert events[0]["reason"] == "PodStuck"
    assert metric("resilops_pods_stuck_reported_total", labels) == before + 1


def test_rule_evaluation_counter_counts_pod_events(monkeypatch):
    core_api = FakeCoreApi()
    install(monkeypatch, core_api)
    before = metric("resilops_rule_evaluations_total", {"result": "ignore"})

    run_watch(meta={**OWNED_POD, "annotations": {}}, status=BASELINE)

    assert metric("resilops_rule_evaluations_total", {"result": "ignore"}) == before + 1


def test_cooldown_gauge_counts_only_active_deployments():
    handlers._last_action["fresh"] = time.time()
    handlers._last_action["expired"] = time.time() - handlers.COOLDOWN_SECONDS - 1
    assert metric("resilops_cooldown_owners") == 1
