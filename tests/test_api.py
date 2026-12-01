import time
from types import SimpleNamespace
from prometheus_client import REGISTRY
import pytest
from kubernetes.client.rest import ApiException

from src.resilops import handlers

CRASH = {
    "containerStatuses": [
        {"name": "app", "restartCount": 4, "state": {"waiting": {"reason": "CrashLoopBackOff"}}}
    ]
}
STUCK = {
    "containerStatuses": [
        {"name": "app", "restartCount": 0, "state": {"waiting": {"reason": "ImagePullBackOff"}}}
    ]
}
OWNED_POD = {"uid": "pod-1", "ownerReferences": [{"uid": "owner-1"}]}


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


class FakeApi:
    """Stands in for kubernetes.client.CoreV1Api. data=None means the ConfigMap does not exist."""

    def __init__(self, data=None, read_error=None, delete_error=None, write_error=None):
        self.data = data
        self.read_error = read_error
        self.delete_error = delete_error
        self.write_error = write_error
        self.deleted = []
        self.created = 0
        self.replaced = 0

    def delete_namespaced_pod(self, name, namespace):
        if self.delete_error:
            raise self.delete_error
        self.deleted.append((namespace, name))

    def read_namespaced_config_map(self, name, namespace):
        if self.read_error:
            raise self.read_error
        if self.data is None:
            raise ApiException(status=404, reason="Not Found")
        return SimpleNamespace(data=dict(self.data))

    def replace_namespaced_config_map(self, name, namespace, body):
        if self.write_error:
            raise self.write_error
        if self.data is None:
            raise ApiException(status=404, reason="Not Found")
        self.data = dict(body.data)
        self.replaced += 1

    def create_namespaced_config_map(self, namespace, body):
        if self.write_error:
            raise self.write_error
        self.data = dict(body.data)
        self.created += 1


@pytest.fixture(autouse=True)
def clean_state():
    handlers._last_action.clear()
    handlers._reported.clear()
    handlers._state_loaded = False
    yield
    handlers._last_action.clear()
    handlers._reported.clear()
    handlers._state_loaded = False


@pytest.fixture
def events(monkeypatch):
    recorded = []
    monkeypatch.setattr(handlers.kopf, "event", lambda body, **kw: recorded.append(kw))
    return recorded


def install(monkeypatch, api):
    monkeypatch.setattr(handlers.client, "CoreV1Api", lambda: api)


def run_watch(meta=OWNED_POD, status=CRASH, namespace="default", name="app-1"):
    logger = FakeLogger()
    handlers.watch_pods(
        event={}, status=status, meta=meta, name=name,
        namespace=namespace, body={}, logger=logger,
    )
    return logger


# --- load_state ---

def test_load_state_returns_empty_when_configmap_missing():
    assert handlers.load_state(FakeApi(data=None)) == {}


def test_load_state_parses_and_prunes(monkeypatch):
    monkeypatch.setattr(handlers, "time", SimpleNamespace(time=lambda: 1000.0))
    data = {"old": str(1000.0 - handlers.COOLDOWN_SECONDS - 1), "new": "990.0"}
    assert handlers.load_state(FakeApi(data=data)) == {"new": 990.0}


def test_load_state_raises_on_other_api_errors():
    api = FakeApi(read_error=ApiException(status=500, reason="boom"))
    with pytest.raises(ApiException):
        handlers.load_state(api)


# --- save_state ---

def test_save_state_creates_configmap_when_missing():
    api = FakeApi(data=None)
    handlers.save_state(api, {"a": 1.5})
    assert api.created == 1
    assert api.data == {"a": "1.5"}


def test_save_state_replaces_existing_configmap():
    api = FakeApi(data={"old": "1"})
    handlers.save_state(api, {"a": 1.5})
    assert api.replaced == 1
    assert api.data == {"a": "1.5"}


def test_save_state_raises_on_other_api_errors():
    api = FakeApi(data={}, write_error=ApiException(status=500, reason="boom"))
    with pytest.raises(ApiException):
        handlers.save_state(api, {"a": 1.5})


# --- ensure_state_loaded / persist_state ---

def test_ensure_state_loaded_restores_cooldown(monkeypatch):
    api = FakeApi(data={"owner-1": str(time.time() - 10)})
    install(monkeypatch, api)
    handlers.ensure_state_loaded(FakeLogger())
    assert "owner-1" in handlers._last_action


def test_ensure_state_loaded_only_loads_once(monkeypatch):
    api = FakeApi(data={"owner-1": str(time.time())})
    install(monkeypatch, api)
    handlers.ensure_state_loaded(FakeLogger())
    api.data = {"owner-2": str(time.time())}
    handlers.ensure_state_loaded(FakeLogger())
    assert set(handlers._last_action) == {"owner-1"}


def test_ensure_state_loaded_survives_api_error(monkeypatch):
    api = FakeApi(read_error=ApiException(status=500, reason="boom"))
    install(monkeypatch, api)
    logger = FakeLogger()
    handlers.ensure_state_loaded(logger)
    assert handlers._last_action == {}
    assert "error" in logger.levels()


def test_persist_state_writes_cooldown(monkeypatch):
    api = FakeApi(data=None)
    install(monkeypatch, api)
    handlers._last_action["owner-1"] = time.time()
    handlers.persist_state(FakeLogger())
    assert "owner-1" in api.data


def test_persist_state_logs_errors_and_keeps_going(monkeypatch):
    api = FakeApi(data={}, write_error=ApiException(status=500, reason="boom"))
    install(monkeypatch, api)
    handlers._last_action["owner-1"] = time.time()
    logger = FakeLogger()
    handlers.persist_state(logger)
    assert "error" in logger.levels()


# --- watch_pods against the fake API ---

def test_watch_deletes_pod_records_event_and_saves_state(monkeypatch, events):
    api = FakeApi()
    install(monkeypatch, api)
    run_watch()
    assert api.deleted == [("default", "app-1")]
    assert "owner-1" in handlers._last_action
    assert "owner-1" in api.data
    assert events[0]["reason"] == "CrashLoopHealing"
    assert events[0]["type"] == "Warning"


def test_watch_dry_run_changes_nothing(monkeypatch, events):
    monkeypatch.setattr(handlers, "DRY_RUN", True)
    api = FakeApi()
    install(monkeypatch, api)
    run_watch()
    assert api.deleted == []
    assert events == []
    assert handlers._last_action == {}


def test_watch_failed_delete_records_nothing(monkeypatch, events):
    api = FakeApi(delete_error=ApiException(status=500, reason="boom"))
    install(monkeypatch, api)
    logger = run_watch()
    assert api.deleted == []
    assert events == []
    assert handlers._last_action == {}
    assert "error" in logger.levels()


def test_watch_respects_cooldown(monkeypatch, events):
    api = FakeApi()
    install(monkeypatch, api)
    handlers._last_action["owner-1"] = time.time()
    run_watch()
    assert api.deleted == []
    assert events == []


def test_watch_leaves_pod_without_owner_alone(monkeypatch, events):
    api = FakeApi()
    install(monkeypatch, api)
    run_watch(meta={"uid": "pod-1"})
    assert api.deleted == []
    assert events == []


def test_watch_reports_stuck_pod_once_and_never_deletes(monkeypatch, events):
    api = FakeApi()
    install(monkeypatch, api)
    run_watch(status=STUCK)
    run_watch(status=STUCK)
    assert api.deleted == []
    assert len(events) == 1
    assert events[0]["reason"] == "PodStuck"


def test_watch_honours_cooldown_stored_before_a_restart(monkeypatch, events):
    api = FakeApi(data={"owner-1": str(time.time())})
    install(monkeypatch, api)
    run_watch()
    assert api.deleted == []
    assert events == []

    # --- metrics ---

def metric(name, labels=None):
    return REGISTRY.get_sample_value(name, labels or {}) or 0.0


def test_healed_counter_counts_a_delete(monkeypatch, events):
    install(monkeypatch, FakeApi())
    labels = {"namespace": "default"}
    before = metric("resilops_pods_healed_total", labels)
    run_watch()
    assert metric("resilops_pods_healed_total", labels) == before + 1


def test_dry_run_is_not_counted(monkeypatch, events):
    monkeypatch.setattr(handlers, "DRY_RUN", True)
    install(monkeypatch, FakeApi())
    labels = {"namespace": "default"}
    before = metric("resilops_pods_healed_total", labels)
    run_watch()
    assert metric("resilops_pods_healed_total", labels) == before


def test_failed_delete_counts_an_error(monkeypatch, events):
    api = FakeApi(delete_error=ApiException(status=500, reason="boom"))
    install(monkeypatch, api)
    before = metric("resilops_delete_errors_total")
    run_watch()
    assert metric("resilops_delete_errors_total") == before + 1


def test_stuck_pods_are_counted_once(monkeypatch, events):
    install(monkeypatch, FakeApi())
    labels = {"reason": "ImagePullBackOff"}
    before = metric("resilops_pods_stuck_reported_total", labels)
    run_watch(status=STUCK)
    run_watch(status=STUCK)
    assert metric("resilops_pods_stuck_reported_total", labels) == before + 1


def test_cooldown_gauge_counts_only_active_owners():
    handlers._last_action["fresh"] = time.time()
    handlers._last_action["expired"] = time.time() - handlers.COOLDOWN_SECONDS - 1
    assert metric("resilops_cooldown_owners") == 1