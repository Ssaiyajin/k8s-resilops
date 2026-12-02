from types import SimpleNamespace

import pytest

from src.resilops import handlers


def make_status(reason=None, restarts=0):
    state = {"waiting": {"reason": reason}} if reason else {"running": {}}
    return {"containerStatuses": [{"name": "app", "restartCount": restarts, "state": state}]}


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


def fake_clock(monkeypatch, now):
    monkeypatch.setattr(handlers, "time", SimpleNamespace(time=lambda: now))


def meta_with_owner(uid="rs-1", **extra):
    return {
        "uid": "pod-1",
        "annotations": {handlers.OPT_IN_ANNOTATION: "true"},
        "ownerReferences": [
            {"kind": "ReplicaSet", "name": "app-rs", "uid": uid, "controller": True}
        ],
        **extra,
    }


def test_detects_crash_loop():
    assert handlers.find_crash_loop(make_status("CrashLoopBackOff", 6)) == ("app", 6)


def test_ignores_other_waiting_reasons():
    assert handlers.find_crash_loop(make_status("ContainerCreating")) is None


def test_ignores_running_container():
    assert handlers.find_crash_loop(make_status()) is None


def test_handles_missing_status():
    assert handlers.find_crash_loop(None) is None
    assert handlers.find_crash_loop({}) is None


def test_finds_stuck_image_errors():
    assert handlers.find_stuck(make_status("ImagePullBackOff")) == ("app", "ImagePullBackOff")
    assert handlers.find_stuck(make_status("CrashLoopBackOff", 6)) is None


def test_requires_opt_in_annotation():
    meta = meta_with_owner()
    meta["annotations"] = {}
    assert handlers.decide("default", meta, make_status("CrashLoopBackOff"), {"app": 6}).action == "ignore"


def test_ignores_namespaces_outside_the_target():
    assert handlers.decide("other", meta_with_owner(), make_status(), {}).action == "ignore"
    assert handlers.decide("kube-system", meta_with_owner(), make_status(), {}).action == "ignore"


def test_ignores_terminating_pods():
    meta = meta_with_owner(deletionTimestamp="2026-11-29T02:00:00Z")
    assert handlers.decide("default", meta, make_status("CrashLoopBackOff"), {"app": 6}).action == "ignore"


def test_restarts_at_the_configured_observed_restart_threshold():
    status = make_status("CrashLoopBackOff", 6)
    assert handlers.decide(
        "default",
        meta_with_owner(),
        status,
        {"app": handlers.RESTART_THRESHOLD - 1},
    ).action == "ignore"
    decision = handlers.decide(
        "default",
        meta_with_owner(),
        status,
        {"app": handlers.RESTART_THRESHOLD},
    )
    assert decision.action == "restart"
    assert decision.restarts == handlers.RESTART_THRESHOLD
    assert decision.container == "app"


def test_restarts_for_a_qualifying_container_when_another_is_below_threshold():
    status = {
        "containerStatuses": [
            {"name": "sidecar", "state": {"waiting": {"reason": "CrashLoopBackOff"}}},
            {"name": "app", "state": {"waiting": {"reason": "CrashLoopBackOff"}}},
        ]
    }
    decision = handlers.decide(
        "default",
        meta_with_owner(),
        status,
        {"sidecar": 2, "app": handlers.RESTART_THRESHOLD},
    )
    assert decision.action == "restart"
    assert decision.container == "app"


def test_does_not_restart_pods_without_a_replicaset_owner():
    decision = handlers.decide(
        "default",
        {"annotations": {handlers.OPT_IN_ANNOTATION: "true"}},
        make_status("CrashLoopBackOff"),
        {"app": 6},
    )
    assert decision.action == "skip"


def test_reports_stuck_pod_before_considering_restart_count():
    decision = handlers.decide(
        "default",
        meta_with_owner(),
        make_status("ImagePullBackOff", 0),
        {"app": 6},
    )
    assert decision.action == "report"
    assert decision.reason == "ImagePullBackOff"


def test_cooldown_is_per_deployment_and_expires(monkeypatch):
    fake_clock(monkeypatch, 1000.0)
    assert handlers.in_cooldown("deployment-1") is False
    handlers._last_action["deployment-1"] = 1000.0
    assert handlers.in_cooldown("deployment-1") is True
    assert handlers.in_cooldown("deployment-2") is False
    fake_clock(monkeypatch, 1000.0 + handlers.COOLDOWN_SECONDS + 1)
    assert handlers.in_cooldown("deployment-1") is False


def test_new_pod_restart_count_is_a_baseline():
    recent, changed = handlers.observe_restarts("pod-1", make_status("CrashLoopBackOff", 8), now=1000)
    assert changed is True
    assert recent == {"app": 0}
    assert handlers._restart_observations["pod-1.app"]["count"] == 8


def test_counts_only_restart_count_increases_within_window():
    handlers.observe_restarts("pod-1", make_status(restarts=0), now=1000)
    recent, changed = handlers.observe_restarts("pod-1", make_status(restarts=6), now=1010)
    assert changed is True
    assert recent == {"app": 6}
    recent, _ = handlers.observe_restarts("pod-1", make_status(restarts=6), now=1011)
    assert recent == {"app": 6}


def test_expires_restart_observations_at_the_window_boundary():
    handlers.observe_restarts("pod-1", make_status(restarts=0), now=1000)
    handlers.observe_restarts("pod-1", make_status(restarts=6), now=1001)
    recent, _ = handlers.observe_restarts(
        "pod-1",
        make_status(restarts=6),
        now=1001 + handlers.RESTART_WINDOW_SECONDS,
    )
    assert recent == {"app": 0}


def test_restart_count_reset_clears_the_previous_window():
    handlers.observe_restarts("pod-1", make_status(restarts=0), now=1000)
    handlers.observe_restarts("pod-1", make_status(restarts=6), now=1001)
    recent, changed = handlers.observe_restarts("pod-1", make_status(restarts=0), now=1002)
    assert changed is True
    assert recent == {"app": 0}


def test_missing_pod_uid_falls_back_to_pod_name():
    recent, changed = handlers.observe_restarts(
        None,
        make_status(restarts=6),
        now=1000,
        pod_name="crasher-1",
    )
    assert changed is True
    assert recent == {"app": 0}
    assert handlers._restart_observations["crasher-1.app"]["count"] == 6


def test_parse_state_reads_legacy_cooldown_format():
    cooldowns, observations = handlers.parse_state({"deployment-1": "1000.5"})
    assert cooldowns == {"deployment-1": 1000.5}
    assert observations == {}


def test_parse_state_round_trips_new_state():
    data = {
        handlers.STATE_KEY: (
            '{"cooldowns":{"deployment-1":1000},'
            '"restart_observations":{"pod-1.app":{"count":6,"timestamps":[990,995]}}}'
        )
    }
    cooldowns, observations = handlers.parse_state(data)
    assert cooldowns == {"deployment-1": 1000.0}
    assert observations == {"pod-1.app": {"count": 6, "timestamps": [990.0, 995.0]}}


def test_parse_state_rejects_malformed_json():
    with pytest.raises(ValueError):
        handlers.parse_state({handlers.STATE_KEY: "not-json"})


def test_prune_state_drops_expired_cooldowns():
    now = 5000.0
    state = {"old": now - handlers.COOLDOWN_SECONDS - 1, "new": now - 10}
    assert handlers.prune_state(state, now) == {"new": now - 10}
