import os
import time
from dataclasses import dataclass

import kopf
from kubernetes import client
from kubernetes.client.rest import ApiException
from prometheus_client import Counter, Gauge, start_http_server


def _env_set(name, default):
    raw = os.environ.get(name, default)
    return {item.strip() for item in raw.split(",") if item.strip()}


IGNORED_NAMESPACES = _env_set("RESILOPS_IGNORED_NAMESPACES", "kube-system,local-path-storage")
RESTART_THRESHOLD = int(os.environ.get("RESILOPS_RESTART_THRESHOLD", "3"))
COOLDOWN_SECONDS = int(os.environ.get("RESILOPS_COOLDOWN_SECONDS", "300"))
DRY_RUN = os.environ.get("RESILOPS_DRY_RUN", "false").lower() == "true"

STATE_NAMESPACE = os.environ.get("RESILOPS_NAMESPACE", "resilops-system")
STATE_NAME = "resilops-state"

# Waiting reasons where deleting the pod cannot help: the replacement fails the same way.
STUCK_REASONS = {
    "ImagePullBackOff",
    "ErrImagePull",
    "InvalidImageName",
    "CreateContainerConfigError",
}

_last_action = {}  # owner uid -> wall-clock time of last delete
_reported = set()  # pod uids already reported as stuck
_state_loaded = False

# --- metrics ---

HEALED = Counter(
    "resilops_pods_healed", "Crash-looping pods deleted by the controller", ["namespace"]
)
DELETE_ERRORS = Counter("resilops_delete_errors", "Pod deletions that failed with an API error")
STUCK_REPORTED = Counter(
    "resilops_pods_stuck_reported",
    "Pods reported as stuck on an image or config problem",
    ["reason"],
)
COOLDOWN_OWNERS = Gauge("resilops_cooldown_owners", "Owners currently in cooldown")
COOLDOWN_OWNERS.set_function(
    lambda: sum(1 for ts in _last_action.values() if time.time() - ts < COOLDOWN_SECONDS)
)


@kopf.on.startup()
def start_metrics(**_):
    start_http_server(int(os.environ.get("RESILOPS_METRICS_PORT", "8000")))


@dataclass(frozen=True)
class Decision:
    action: str  # "ignore", "skip", "report" or "delete"
    reason: str = ""
    container: str = ""
    restarts: int = 0


def _waiting_reason(cs):
    return ((cs.get("state") or {}).get("waiting") or {}).get("reason")


def find_crash_loop(status):
    """Return (container_name, restart_count) if a container is in CrashLoopBackOff."""
    for cs in (status or {}).get("containerStatuses", []):
        if _waiting_reason(cs) == "CrashLoopBackOff":
            return cs["name"], cs.get("restartCount", 0)
    return None


def find_stuck(status):
    """Return (container_name, reason) if a container is stuck on an image or config problem."""
    for cs in (status or {}).get("containerStatuses", []):
        reason = _waiting_reason(cs)
        if reason in STUCK_REASONS:
            return cs["name"], reason
    return None


def owner_uid(meta):
    refs = meta.get("ownerReferences") or []
    return refs[0]["uid"] if refs else None


def in_cooldown(uid):
    last = _last_action.get(uid)
    return last is not None and time.time() - last < COOLDOWN_SECONDS


def decide(namespace, meta, status):
    """Decide what to do with a pod. Never talks to the cluster."""
    if namespace in IGNORED_NAMESPACES or meta.get("deletionTimestamp"):
        return Decision("ignore")

    stuck = find_stuck(status)
    if stuck:
        container, reason = stuck
        return Decision("report", reason, container)

    hit = find_crash_loop(status)
    if not hit:
        return Decision("ignore")
    container, restarts = hit
    if restarts < RESTART_THRESHOLD:
        return Decision("ignore")

    uid = owner_uid(meta)
    if uid is None:
        return Decision("skip", "crash-looping but has no owner, leaving it alone", container, restarts)
    if in_cooldown(uid):
        return Decision("skip", "crash-looping, owner is in cooldown", container, restarts)
    return Decision("delete", "", container, restarts)


# --- cooldown state, kept in a ConfigMap so it survives controller restarts ---

def parse_state(data):
    """Turn ConfigMap data (uid -> text) into uid -> float, skipping bad values."""
    state = {}
    for uid, raw in (data or {}).items():
        try:
            state[uid] = float(raw)
        except (TypeError, ValueError):
            continue
    return state


def prune_state(state, now):
    """Keep only entries whose cooldown has not expired yet."""
    return {uid: ts for uid, ts in state.items() if now - ts < COOLDOWN_SECONDS}


def load_state(api):
    try:
        cm = api.read_namespaced_config_map(STATE_NAME, STATE_NAMESPACE)
    except ApiException as exc:
        if exc.status == 404:
            return {}
        raise
    return prune_state(parse_state(cm.data), time.time())


def save_state(api, state):
    body = client.V1ConfigMap(
        metadata=client.V1ObjectMeta(name=STATE_NAME, namespace=STATE_NAMESPACE),
        data={uid: str(ts) for uid, ts in state.items()},
    )
    try:
        api.replace_namespaced_config_map(STATE_NAME, STATE_NAMESPACE, body)
    except ApiException as exc:
        if exc.status != 404:
            raise
        api.create_namespaced_config_map(STATE_NAMESPACE, body)


def ensure_state_loaded(logger):
    global _state_loaded
    if _state_loaded:
        return
    _state_loaded = True
    try:
        _last_action.update(load_state(client.CoreV1Api()))
    except Exception as exc:
        logger.error(f"could not load cooldown state, starting empty: {exc}")
        return
    logger.info(f"restored cooldown state for {len(_last_action)} owner(s)")


def persist_state(logger):
    fresh = prune_state(_last_action, time.time())
    _last_action.clear()
    _last_action.update(fresh)
    try:
        save_state(client.CoreV1Api(), fresh)
    except Exception as exc:
        logger.error(f"could not save cooldown state: {exc}")


@kopf.on.event("v1", "pods")
def watch_pods(event, status, meta, name, namespace, body, logger, **_):
    ensure_state_loaded(logger)
    decision = decide(namespace, meta, status)
    if decision.action == "ignore":
        return
    if decision.action == "skip":
        logger.info(f"{namespace}/{name}: {decision.reason}")
        return

    if decision.action == "report":
        pod_uid = meta.get("uid")
        if pod_uid in _reported:
            return
        _reported.add(pod_uid)
        STUCK_REPORTED.labels(reason=decision.reason).inc()
        message = (
            f"Container {decision.container} is stuck with {decision.reason}; "
            "deleting the pod would not fix this, check the image name, tag or configuration"
        )
        logger.warning(f"{namespace}/{name}: {message}")
        kopf.event(body, type="Warning", reason="PodStuck", message=message)
        return

    msg = (
        f"{namespace}/{name} container {decision.container} "
        f"crash-looping ({decision.restarts} restarts)"
    )
    if DRY_RUN:
        logger.warning(f"{msg}: would delete pod")
        return

    try:
        client.CoreV1Api().delete_namespaced_pod(name, namespace)
    except ApiException as exc:
        DELETE_ERRORS.inc()
        logger.error(f"{msg}: delete failed ({exc.status} {exc.reason})")
        return
    _last_action[owner_uid(meta)] = time.time()
    HEALED.labels(namespace=namespace).inc()
    persist_state(logger)
    logger.warning(f"{msg}: deleted pod")
    kopf.event(
        body,
        type="Warning",
        reason="CrashLoopHealing",
        message=(
            f"Deleted pod after {decision.restarts} restarts of container "
            f"{decision.container}; its controller will recreate it"
        ),
    )