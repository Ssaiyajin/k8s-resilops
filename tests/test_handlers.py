from types import SimpleNamespace

import pytest

from src.resilops import handlers


def make_status(reason=None, restarts=0):
    state = {"waiting": {"reason": reason}} if reason else {"running": {}}
    return {"containerStatuses": [{"name": "app", "restartCount": restarts, "state": state}]}


@pytest.fixture(autouse=True)
def clean_state():
    handlers._last_action.clear()
    yield
    handlers._last_action.clear()


def fake_clock(monkeypatch, now):
    monkeypatch.setattr(handlers, "time", SimpleNamespace(time=lambda: now))

# --- detection ---

def test_detects_crash_loop():
    assert handlers.find_crash_loop(make_status("CrashLoopBackOff", 4)) == ("app", 4)


def test_ignores_other_waiting_reasons():
    assert handlers.find_crash_loop(make_status("ContainerCreating")) is None


def test_ignores_running_container():
    assert handlers.find_crash_loop(make_status()) is None


def test_handles_missing_status():
    assert handlers.find_crash_loop(None) is None
    assert handlers.find_crash_loop({}) is None


def test_owner_uid():
    assert handlers.owner_uid({"ownerReferences": [{"uid": "abc"}]}) == "abc"
    assert handlers.owner_uid({}) is None


# --- cooldown ---

def test_no_cooldown_for_unknown_owner():
    assert handlers.in_cooldown("abc") is False


def test_cooldown_active_right_after_action(monkeypatch):
    fake_clock(monkeypatch, 1000.0)
    handlers._last_action["abc"] = 1000.0
    assert handlers.in_cooldown("abc") is True


def test_cooldown_expires(monkeypatch):
    handlers._last_action["abc"] = 1000.0
    fake_clock(monkeypatch, 1000.0 + handlers.COOLDOWN_SECONDS + 1)
    assert handlers.in_cooldown("abc") is False


def test_cooldown_is_per_owner(monkeypatch):
    fake_clock(monkeypatch, 1000.0)
    handlers._last_action["abc"] = 1000.0
    assert handlers.in_cooldown("other") is False

# --- decide() ---

CRASH = make_status("CrashLoopBackOff", 4)


def meta_with_owner(uid="abc", **extra):
    return {"ownerReferences": [{"uid": uid}], **extra}


def test_decide_deletes_crash_looping_pod_with_owner():
    d = handlers.decide("default", meta_with_owner(), CRASH)
    assert d.action == "delete"
    assert d.container == "app"
    assert d.restarts == 4


def test_decide_ignores_system_namespaces():
    assert handlers.decide("kube-system", meta_with_owner(), CRASH).action == "ignore"


def test_decide_ignores_terminating_pod():
    meta = meta_with_owner(deletionTimestamp="2026-11-29T02:00:00Z")
    assert handlers.decide("default", meta, CRASH).action == "ignore"


def test_decide_ignores_healthy_pod():
    assert handlers.decide("default", meta_with_owner(), make_status()).action == "ignore"


def test_decide_ignores_below_threshold():
    status = make_status("CrashLoopBackOff", handlers.RESTART_THRESHOLD - 1)
    assert handlers.decide("default", meta_with_owner(), status).action == "ignore"


def test_decide_skips_pod_without_owner():
    d = handlers.decide("default", {}, CRASH)
    assert d.action == "skip"
    assert "no owner" in d.reason


def test_decide_skips_when_owner_in_cooldown(monkeypatch):
    fake_clock(monkeypatch, 1000.0)
    handlers._last_action["abc"] = 1000.0
    d = handlers.decide("default", meta_with_owner(), CRASH)
    assert d.action == "skip"
    assert "cooldown" in d.reason

# --- stuck pods ---

def test_find_stuck_detects_image_pull_backoff():
    assert handlers.find_stuck(make_status("ImagePullBackOff")) == ("app", "ImagePullBackOff")


def test_find_stuck_ignores_crash_loop():
    assert handlers.find_stuck(make_status("CrashLoopBackOff", 5)) is None


def test_decide_reports_stuck_pod():
    d = handlers.decide("default", meta_with_owner(), make_status("ImagePullBackOff"))
    assert d.action == "report"
    assert d.reason == "ImagePullBackOff"


def test_decide_reports_stuck_pod_without_owner():
    assert handlers.decide("default", {}, make_status("ErrImagePull")).action == "report"


def test_decide_ignores_stuck_pod_in_system_namespace():
    status = make_status("ImagePullBackOff")
    assert handlers.decide("kube-system", meta_with_owner(), status).action == "ignore"

# --- persisted cooldown state ---

def test_parse_state_reads_timestamps():
    assert handlers.parse_state({"abc": "1000.5"}) == {"abc": 1000.5}


def test_parse_state_skips_bad_values():
    assert handlers.parse_state({"abc": "oops", "def": "5"}) == {"def": 5.0}


def test_parse_state_handles_none():
    assert handlers.parse_state(None) == {}


def test_prune_state_drops_expired_entries():
    now = 5000.0
    state = {"old": now - handlers.COOLDOWN_SECONDS - 1, "new": now - 10}
    assert handlers.prune_state(state, now) == {"new": now - 10}


def test_prune_state_keeps_everything_fresh():
    now = 5000.0
    state = {"a": now - 1, "b": now - 100}
    assert handlers.prune_state(state, now) == state