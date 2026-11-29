import os, time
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

_last_action = {}  # owner uid -> time of last delete


@dataclass(frozen=True)
class Decision:
    action: str  # "ignore", "skip" or "delete"
    reason: str = ""
    container: str = ""
    restarts: int = 0


def find_crash_loop(status):
    """Return (container_name, restart_count) if a container is in CrashLoopBackOff."""
    for cs in (status or {}).get("containerStatuses", []):
        waiting = (cs.get("state") or {}).get("waiting") or {}
        if waiting.get("reason") == "CrashLoopBackOff":
            return cs["name"], cs.get("restartCount", 0)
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