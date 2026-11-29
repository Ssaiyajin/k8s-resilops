import os
import time
from dataclasses import dataclass

import kopf
from kubernetes import client
from kubernetes.client.rest import ApiException


def _env_set(name, default):
    raw = os.environ.get(name, default)
    return {item.strip() for item in raw.split(",") if item.strip()}


IGNORED_NAMESPACES = _env_set("RESILOPS_IGNORED_NAMESPACES", "kube-system,local-path-storage")
RESTART_THRESHOLD = int(os.environ.get("RESILOPS_RESTART_THRESHOLD", "3"))
COOLDOWN_SECONDS = int(os.environ.get("RESILOPS_COOLDOWN_SECONDS", "300"))
DRY_RUN = os.environ.get("RESILOPS_DRY_RUN", "false").lower() == "true"

# Waiting reasons where deleting the pod cannot help: the replacement fails the same way.
STUCK_REASONS = {
    "ImagePullBackOff",
    "ErrImagePull",
    "InvalidImageName",
    "CreateContainerConfigError",
}

_last_action = {}  # owner uid -> time of last delete
_reported = set()  # pod uids already reported as stuck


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
    return last is not None and time.monotonic() - last < COOLDOWN_SECONDS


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


@kopf.on.event("v1", "pods")
def watch_pods(event, status, meta, name, namespace, body, logger, **_):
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
        logger.error(f"{msg}: delete failed ({exc.status} {exc.reason})")
        return
    _last_action[owner_uid(meta)] = time.monotonic()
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