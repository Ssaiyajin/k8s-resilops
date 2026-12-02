import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import kopf
from kubernetes import client, config
from kubernetes.client.rest import ApiException
from prometheus_client import Counter, Gauge, start_http_server


def _env_set(name, default):
    raw = os.environ.get(name, default)
    return {item.strip() for item in raw.split(",") if item.strip()}


IGNORED_NAMESPACES = _env_set("RESILOPS_IGNORED_NAMESPACES", "kube-system,local-path-storage")
TARGET_NAMESPACES = _env_set("RESILOPS_TARGET_NAMESPACES", "default")
RESTART_THRESHOLD = int(os.environ.get("RESILOPS_RESTART_THRESHOLD", "5"))
RESTART_WINDOW_SECONDS = int(os.environ.get("RESILOPS_RESTART_WINDOW_SECONDS", "600"))
COOLDOWN_SECONDS = int(os.environ.get("RESILOPS_COOLDOWN_SECONDS", "300"))
DRY_RUN = os.environ.get("RESILOPS_DRY_RUN", "false").lower() == "true"

STATE_NAMESPACE = os.environ.get("RESILOPS_NAMESPACE", "resilops-system")
STATE_NAME = "resilops-state"
STATE_KEY = "state.json"
OPT_IN_ANNOTATION = "resilops.io/enabled"
RESTART_ANNOTATION = "resilops.io/restarted-at"

STUCK_REASONS = {
    "ImagePullBackOff",
    "ErrImagePull",
    "InvalidImageName",
    "CreateContainerConfigError",
}

_last_action = {}  # deployment uid -> wall-clock time of the last rollout restart
_restart_observations = {}  # pod/container key -> last count and observed restart times
_reported = set()  # pod uids already reported as stuck
_state_loaded = False

RULE_EVALUATIONS = Counter(
    "resilops_rule_evaluations",
    "Pod events evaluated by the crash-loop rule",
    ["result"],
)
DEPLOYMENTS_RESTARTED = Counter(
    "resilops_deployments_restarted",
    "Deployment rollout restarts triggered by the controller",
    ["namespace"],
)
ERRORS = Counter(
    "resilops_errors",
    "Controller operations that failed",
    ["operation"],
)
STUCK_REPORTED = Counter(
    "resilops_pods_stuck_reported",
    "Pods reported as stuck on an image or config problem",
    ["reason"],
)
COOLDOWN_OWNERS = Gauge("resilops_cooldown_owners", "Deployments currently in cooldown")
COOLDOWN_OWNERS.set_function(
    lambda: sum(1 for ts in _last_action.values() if time.time() - ts < COOLDOWN_SECONDS)
)

for result in (
    "ignore",
    "skip",
    "report",
    "error",
    "cooldown",
    "dry_run",
    "restart",
    "state_error",
):
    RULE_EVALUATIONS.labels(result=result)
for namespace in TARGET_NAMESPACES:
    DEPLOYMENTS_RESTARTED.labels(namespace=namespace)
for operation in ("load_state", "save_state", "resolve_deployment", "restart_deployment"):
    ERRORS.labels(operation=operation)
for reason in STUCK_REASONS:
    STUCK_REPORTED.labels(reason=reason)


@kopf.on.startup()
def start_metrics(logger, **_):
    config.load_incluster_config()
    start_http_server(int(os.environ.get("RESILOPS_METRICS_PORT", "8000")))
    ensure_state_loaded(logger)


@dataclass(frozen=True)
class Decision:
    action: str  # "ignore", "skip", "report" or "restart"
    reason: str = ""
    container: str = ""
    restarts: int = 0


def _waiting_reason(container_status):
    return ((container_status.get("state") or {}).get("waiting") or {}).get("reason")


def find_crash_loop(status):
    """Return (container_name, restart_count) for the first CrashLoopBackOff container."""
    for container_status in (status or {}).get("containerStatuses", []):
        if _waiting_reason(container_status) == "CrashLoopBackOff":
            return container_status["name"], container_status.get("restartCount", 0)
    return None


def find_stuck(status):
    """Return (container_name, reason) for an image or configuration failure."""
    for container_status in (status or {}).get("containerStatuses", []):
        reason = _waiting_reason(container_status)
        if reason in STUCK_REASONS:
            return container_status["name"], reason
    return None


def is_opted_in(meta):
    annotations = meta.get("annotations") or {}
    return annotations.get(OPT_IN_ANNOTATION, "").lower() == "true"


def _controller_owner(references):
    references = references or []
    for reference in references:
        if reference.get("controller"):
            return reference
    return references[0] if references else None


def decide(namespace, meta, status, recent_restarts):
    """Apply the restart rule to pod data without making Kubernetes API calls."""
    if namespace not in TARGET_NAMESPACES or namespace in IGNORED_NAMESPACES:
        return Decision("ignore")
    if not is_opted_in(meta) or meta.get("deletionTimestamp"):
        return Decision("ignore")

    stuck = find_stuck(status)
    if stuck:
        container, reason = stuck
        return Decision("report", reason, container)

    hit = None
    for container_status in (status or {}).get("containerStatuses", []):
        if _waiting_reason(container_status) != "CrashLoopBackOff":
            continue
        container = container_status["name"]
        restarts = recent_restarts.get(container, 0)
        if restarts >= RESTART_THRESHOLD:
            hit = container, restarts
            break
    if not hit:
        return Decision("ignore")
    container, restarts = hit

    owner = _controller_owner(meta.get("ownerReferences"))
    if not owner or owner.get("kind") != "ReplicaSet":
        return Decision("skip", "crash-looping pod is not owned by a ReplicaSet", container, restarts)
    return Decision("restart", "", container, restarts)


def _api_owner(reference):
    return {
        "kind": reference.kind,
        "name": reference.name,
        "uid": reference.uid,
        "controller": reference.controller,
    }


def resolve_deployment(api, namespace, pod_meta):
    """Resolve and validate the Deployment that owns an opted-in pod."""
    replica_set_ref = _controller_owner(pod_meta.get("ownerReferences"))
    if not replica_set_ref or replica_set_ref.get("kind") != "ReplicaSet":
        return None

    replica_set = api.read_namespaced_replica_set(replica_set_ref["name"], namespace)
    if replica_set.metadata.uid != replica_set_ref.get("uid"):
        return None

    deployment_ref = _controller_owner(
        [_api_owner(reference) for reference in replica_set.metadata.owner_references or []]
    )
    if not deployment_ref or deployment_ref.get("kind") != "Deployment":
        return None

    deployment = api.read_namespaced_deployment(deployment_ref["name"], namespace)
    if deployment.metadata.uid != deployment_ref.get("uid"):
        return None
    annotations = deployment.spec.template.metadata.annotations or {}
    if annotations.get(OPT_IN_ANNOTATION, "").lower() != "true":
        return None
    return deployment


def in_cooldown(uid, now=None):
    last = _last_action.get(uid)
    return last is not None and (time.time() if now is None else now) - last < COOLDOWN_SECONDS


def parse_state(data):
    """Read persisted cooldowns and restart observations, including the previous flat format."""
    if not data or STATE_KEY not in data:
        cooldowns = {}
        for uid, raw in (data or {}).items():
            try:
                cooldowns[uid] = float(raw)
            except (TypeError, ValueError):
                continue
        return cooldowns, {}

    payload = json.loads(data[STATE_KEY])
    cooldowns = {uid: float(ts) for uid, ts in payload.get("cooldowns", {}).items()}
    observations = {}
    for key, record in payload.get("restart_observations", {}).items():
        observations[key] = {
            "count": int(record["count"]),
            "timestamps": [float(ts) for ts in record["timestamps"]],
        }
    return cooldowns, observations


def prune_state(state, now):
    return {uid: ts for uid, ts in state.items() if now - ts < COOLDOWN_SECONDS}


def prune_restart_state(state, now):
    cutoff = now - RESTART_WINDOW_SECONDS
    return {
        key: {
            "count": record["count"],
            "timestamps": [ts for ts in record["timestamps"] if ts > cutoff],
        }
        for key, record in state.items()
    }


def load_state(api):
    try:
        config_map = api.read_namespaced_config_map(STATE_NAME, STATE_NAMESPACE)
    except ApiException as exc:
        if exc.status == 404:
            return {}, {}
        raise
    cooldowns, observations = parse_state(config_map.data)
    now = time.time()
    return prune_state(cooldowns, now), prune_restart_state(observations, now)


def save_state(api, cooldowns, observations):
    payload = {
        "cooldowns": cooldowns,
        "restart_observations": observations,
    }
    body = client.V1ConfigMap(
        metadata=client.V1ObjectMeta(name=STATE_NAME, namespace=STATE_NAMESPACE),
        data={STATE_KEY: json.dumps(payload, separators=(",", ":"))},
    )
    try:
        existing = api.read_namespaced_config_map(STATE_NAME, STATE_NAMESPACE)
    except ApiException as exc:
        if exc.status != 404:
            raise
        api.create_namespaced_config_map(STATE_NAMESPACE, body)
        return

    body.metadata.resource_version = existing.metadata.resource_version
    try:
        api.replace_namespaced_config_map(STATE_NAME, STATE_NAMESPACE, body)
    except ApiException as exc:
        if exc.status != 404:
            raise
        api.create_namespaced_config_map(STATE_NAMESPACE, body)


def ensure_state_loaded(logger):
    global _state_loaded
    if _state_loaded:
        return True
    try:
        cooldowns, observations = load_state(client.CoreV1Api())
    except Exception as exc:
        ERRORS.labels(operation="load_state").inc()
        logger.error(f"could not load controller state; will retry on the next pod event: {exc}")
        return False

    # Mark loaded only after a successful read so transient API failures are retried.
    _last_action.update(cooldowns)
    _restart_observations.update(observations)
    _state_loaded = True
    logger.info(
        f"restored cooldown state for {len(_last_action)} deployment(s) and "
        f"restart history for {len(_restart_observations)} container(s)"
    )
    return True


def persist_state(logger):
    now = time.time()
    fresh_cooldowns = prune_state(_last_action, now)
    fresh_observations = prune_restart_state(_restart_observations, now)
    _last_action.clear()
    _last_action.update(fresh_cooldowns)
    _restart_observations.clear()
    _restart_observations.update(fresh_observations)
    try:
        save_state(client.CoreV1Api(), fresh_cooldowns, fresh_observations)
    except Exception as exc:
        ERRORS.labels(operation="save_state").inc()
        logger.error(f"could not save controller state: {exc}")


def observe_restarts(pod_uid, status, now=None, pod_name=None):
    """Track restart-count increases in the rolling window for each container."""
    pod_key = pod_uid or pod_name
    if not pod_key:
        return {}, False
    now = time.time() if now is None else now
    cutoff = now - RESTART_WINDOW_SECONDS
    recent = {}
    changed = False
    for container_status in (status or {}).get("containerStatuses", []):
        name = container_status["name"]
        count = int(container_status.get("restartCount", 0))
        key = f"{pod_key}.{name}"
        record = _restart_observations.get(key)
        if record is None:
            # Existing cumulative counts cannot be assigned reliable restart times.
            _restart_observations[key] = {"count": count, "timestamps": []}
            record = _restart_observations[key]
            changed = True
        elif count < record["count"]:
            record["count"] = count
            record["timestamps"] = []
            changed = True
        elif count > record["count"]:
            delta = count - record["count"]
            record["count"] = count
            record["timestamps"].extend([now] * min(delta, RESTART_THRESHOLD + 1))
            changed = True

        record["timestamps"] = [ts for ts in record["timestamps"] if ts > cutoff]
        record["timestamps"] = record["timestamps"][-(RESTART_THRESHOLD + 1):]
        recent[name] = len(record["timestamps"])
    return recent, changed


@kopf.on.event("v1", "pods")
def watch_pods(event, status, meta, name, namespace, body, logger, **_):
    if (
        namespace not in TARGET_NAMESPACES
        or namespace in IGNORED_NAMESPACES
        or not is_opted_in(meta)
        or meta.get("deletionTimestamp")
    ):
        RULE_EVALUATIONS.labels(result="ignore").inc()
        return

    if not ensure_state_loaded(logger):
        RULE_EVALUATIONS.labels(result="state_error").inc()
        return

    recent_restarts, state_changed = observe_restarts(
        meta.get("uid"),
        status,
        pod_name=name,
    )
    if state_changed:
        persist_state(logger)

    decision = decide(namespace, meta, status, recent_restarts)
    if decision.action == "ignore":
        RULE_EVALUATIONS.labels(result="ignore").inc()
        return
    if decision.action == "skip":
        RULE_EVALUATIONS.labels(result="skip").inc()
        logger.info(f"{namespace}/{name}: {decision.reason}")
        return

    if decision.action == "report":
        RULE_EVALUATIONS.labels(result="report").inc()
        pod_uid = meta.get("uid")
        if pod_uid in _reported:
            return
        _reported.add(pod_uid)
        STUCK_REPORTED.labels(reason=decision.reason).inc()
        message = (
            f"Container {decision.container} is stuck with {decision.reason}; "
            "a Deployment restart would not fix the image or configuration"
        )
        logger.warning(f"{namespace}/{name}: {message}")
        kopf.event(body, type="Warning", reason="PodStuck", message=message)
        return

    apps_api = client.AppsV1Api()
    try:
        deployment = resolve_deployment(apps_api, namespace, meta)
    except ApiException as exc:
        RULE_EVALUATIONS.labels(result="error").inc()
        ERRORS.labels(operation="resolve_deployment").inc()
        logger.error(
            f"{namespace}/{name}: could not resolve owning Deployment "
            f"({exc.status} {exc.reason})"
        )
        return
    if deployment is None:
        RULE_EVALUATIONS.labels(result="skip").inc()
        logger.info(f"{namespace}/{name}: opted-in pod has no current Deployment owner")
        return

    deployment_uid = deployment.metadata.uid
    if in_cooldown(deployment_uid):
        RULE_EVALUATIONS.labels(result="cooldown").inc()
        logger.info(f"{namespace}/{deployment.metadata.name}: Deployment is in cooldown")
        return

    message = (
        f"{namespace}/{name} container {decision.container} restarted "
        f"{decision.restarts} times in {RESTART_WINDOW_SECONDS} seconds"
    )
    if DRY_RUN:
        RULE_EVALUATIONS.labels(result="dry_run").inc()
        logger.warning(f"{message}: would restart Deployment {deployment.metadata.name}")
        return

    restarted_at = datetime.now(timezone.utc).isoformat()
    patch = {
        "spec": {
            "template": {
                "metadata": {
                    "annotations": {RESTART_ANNOTATION: restarted_at},
                }
            }
        }
    }
    try:
        apps_api.patch_namespaced_deployment(
            deployment.metadata.name,
            namespace,
            patch,
        )
    except ApiException as exc:
        RULE_EVALUATIONS.labels(result="error").inc()
        ERRORS.labels(operation="restart_deployment").inc()
        logger.error(
            f"{namespace}/{deployment.metadata.name}: Deployment restart failed "
            f"({exc.status} {exc.reason})"
        )
        return

    RULE_EVALUATIONS.labels(result="restart").inc()
    _last_action[deployment_uid] = time.time()
    DEPLOYMENTS_RESTARTED.labels(namespace=namespace).inc()
    persist_state(logger)
    logger.warning(f"{message}: restarted Deployment {deployment.metadata.name}")
    kopf.event(
        body,
        type="Warning",
        reason="DeploymentRestarted",
        message=(
            f"Restarted Deployment {deployment.metadata.name} after "
            f"{decision.restarts} container restarts in {RESTART_WINDOW_SECONDS} seconds"
        ),
    )
